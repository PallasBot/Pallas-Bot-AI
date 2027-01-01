from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from itertools import batched
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable

from redis.exceptions import WatchError

from app.core.config import settings
from app.core.redis_client import ping_redis_sync, redis_client
from app.schemas.runtime_api import RuntimeErrorBody

MediaCapabilityId = Literal["media.sing", "media.tts", "media.play", "media.request", "media.draw"]
_MEDIA_CAPABILITIES = frozenset({"media.sing", "media.tts", "media.play", "media.request", "media.draw"})

_TASK_LOCK = Lock()
_MEMORY_TASKS: dict[str, MediaTaskRecord] = {}
_MAX_MEMORY_TASKS = 500
_KEY_PREFIX = "media:task:"
_REQUEST_KEY_PREFIX = "media:task_request:"
_ORDER = "media:inventory:v1:submitted"
_EXPIRY = "media:inventory:v1:expiry"
_SUMMARY = "media:inventory:v1:summary"
_READY = "media:inventory:v1:ready"
_DEFAULT_TTL_SEC = 604_800
_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "timeout"})
_GET_RECORD_BY_REQUEST = """
local task_id = redis.call('GET', KEYS[1])
if not task_id then
    return nil
end
return redis.call('GET', ARGV[1] .. task_id)
"""
_METADATA_FIELDS = frozenset({
    "song_id",
    "speaker",
    "key",
    "chunk_index",
    "sing_length",
    "text_chars",
    "file_size",
    "celery_task_id",
})
_CALLBACK_FIELDS = frozenset({
    "callback_state",
    "callback_result_code",
    "bot_callback_notified",
    "callback_finished_at",
})


@dataclass
class MediaTaskRecord:
    task_id: str
    request_id: str
    capability: MediaCapabilityId
    state: str
    provider_id: str
    backend_id: str
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    failure_class: str | None = None
    error: RuntimeErrorBody | None = None
    data: dict[str, Any] | None = None
    celery_task_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    bot_callback_notified: bool = False
    callback_state: str | None = None
    callback_finished_at: float | None = None
    callback_result_code: str | None = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0
    submission_fingerprint: str | None = None
    dispatch_confirmed_at: float | None = None
    execution_observed_at: float | None = None
    execution_attempt_id: str | None = None
    last_progress_at: float | None = None
    # Reconciliation supplies an observation cutoff, not a measured finish.
    result_observed: bool = False


def media_task_ttl_sec() -> int:
    raw = int(getattr(settings, "media_task_ttl_sec", _DEFAULT_TTL_SEC) or _DEFAULT_TTL_SEC)
    return max(300, min(raw, 7 * 86_400))


def redis_task_store_enabled() -> bool:
    return ping_redis_sync()


def clear_media_task_store() -> None:
    with _TASK_LOCK:
        _MEMORY_TASKS.clear()


def public_metadata(data: Any) -> dict[str, Any]:
    """Keep only bounded media descriptors, never raw prompts, text, token or paths."""
    if not isinstance(data, dict):
        return {}
    result: dict[str, Any] = {}
    for key in _METADATA_FIELDS:
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            result[key] = value
        elif key in {"speaker", "song_id", "celery_task_id"} and isinstance(value, str):
            result[key] = value[:128]
    return result


def cache_task_record(record: MediaTaskRecord) -> None:
    with _TASK_LOCK:
        _MEMORY_TASKS[record.task_id] = record
        # A running task must not disappear simply because 500 tasks were submitted.
        terminal = sorted(
            (item for item in _MEMORY_TASKS.values() if item.state in _TERMINAL_STATES),
            key=lambda item: item.finished_at or item.submitted_at,
            reverse=True,
        )
        for item in terminal[_MAX_MEMORY_TASKS:]:
            _MEMORY_TASKS.pop(item.task_id, None)


def store_task_record(record: MediaTaskRecord) -> None:
    record.payload = public_metadata(record.payload)
    if record.data is not None:
        record.data = public_metadata(record.data)
    cache_task_record(record)
    persist_task_record(record)


def decode_record(raw: str | bytes | None) -> MediaTaskRecord | None:
    try:
        data = json.loads(raw) if raw else None
        return record_from_dict(data) if isinstance(data, dict) else None
    except (TypeError, ValueError, OverflowError):
        return None


def get_record(task_id: str) -> MediaTaskRecord | None:
    # Redis is authoritative whenever available: workers advance records independently
    # of API process-local caches, and a missing key may mean its history expired.
    if redis_task_store_enabled():
        try:
            record = decode_record(redis_client().get(task_key(task_id)))
            if record is not None:
                cache_task_record(record)
            return record
        except Exception:
            pass
    with _TASK_LOCK:
        return _MEMORY_TASKS.get(task_id)


def apply_task_changes(record: MediaTaskRecord, changes: dict[str, Any], stage: dict[str, Any] | None) -> bool:
    changes = dict(changes)
    if record.state in _TERMINAL_STATES:
        # Terminal execution results cannot be reopened by a late stage, queue
        # response or stale polling result. Callback delivery remains independent.
        changes = {key: value for key, value in changes.items() if key in _CALLBACK_FIELDS}
        stage = None
    elif record.state == "running" and changes.get("state") in {"queued", "pending"}:
        changes.pop("state")
    if record.callback_state == "acknowledged":
        changes = {key: value for key, value in changes.items() if key not in _CALLBACK_FIELDS}
    for immutable_fact in ("started_at", "dispatch_confirmed_at", "execution_observed_at", "celery_task_id"):
        if getattr(record, immutable_fact) is not None:
            changes.pop(immutable_fact, None)
    updated_at = changes.pop("updated_at", None)
    changed = False
    if stage is not None:
        event_id = stage.get("event_id")
        last = record.stages[-1] if record.stages else None
        duplicate = bool(event_id and any(item.get("event_id") == event_id for item in record.stages))
        duplicate = duplicate or (
            last is not None and all(last.get(key) == stage.get(key) for key in ("stage", "status", "detail"))
        )
        if duplicate:
            return False
        record.stages = sorted([*record.stages, stage], key=lambda item: item.get("at", 0))[-100:]
        changed = True
        if stage.get("stage") != "queued":
            changes["last_progress_at"] = stage["at"]
    if "last_progress_at" in changes:
        changes["last_progress_at"] = max(record.last_progress_at or 0, changes["last_progress_at"])
    for key, value in changes.items():
        if getattr(record, key) != value:
            setattr(record, key, value)
            changed = True
    if changed and updated_at is not None:
        record.updated_at = max(record.updated_at, updated_at)
    return changed


def update_redis_task_record(
    task_id: str,
    changes: dict[str, Any],
    append_stage: dict[str, Any] | None,
    *,
    guard: Callable[[MediaTaskRecord], bool] | None = None,
) -> MediaTaskRecord | None:
    client = redis_client()
    for _ in range(5):
        try:
            with client.pipeline() as pipe:
                record = apply_redis_transaction(pipe, task_id, changes, append_stage, guard=guard)
            if record is not None:
                cache_task_record(record)
            return record
        except WatchError:
            continue
    # Never replace a newer persisted record with an outdated memory copy.
    return None


def apply_redis_transaction(
    pipe: Any,
    task_id: str,
    changes: dict[str, Any],
    append_stage: dict[str, Any] | None,
    *,
    guard: Callable[[MediaTaskRecord], bool] | None = None,
) -> MediaTaskRecord | None:
    pipe.watch(task_key(task_id))
    record = decode_record(pipe.get(task_key(task_id)))
    if record is None or (guard is not None and not guard(record)):
        return None
    # An expired reservation or changed index must not be recreated by an old worker.
    if record.request_id:
        index = request_task_key(record.request_id)
        pipe.watch(index)
        if pipe.get(index) != record.task_id:
            return None
    if not apply_task_changes(record, changes, append_stage):
        return record
    pipe.multi()
    _write_record(pipe, record)
    expected = [True, True] if record.request_id else [True]
    if pipe.execute()[: len(expected)] != expected:
        return None
    return record


def update_task_record(
    task_id: str,
    *,
    append_stage: dict[str, Any] | None = None,
    guard: Callable[[MediaTaskRecord], bool] | None = None,
    **changes: Any,
) -> MediaTaskRecord | None:
    if redis_task_store_enabled():
        try:
            return update_redis_task_record(task_id, changes, append_stage, guard=guard)
        except Exception:
            pass
    with _TASK_LOCK:
        record = _MEMORY_TASKS.get(task_id)
        if record is None or (guard is not None and not guard(record)):
            return None
        apply_task_changes(record, changes, append_stage)
        return record


def update_shared_task_record(
    task_id: str,
    *,
    guard: Callable[[MediaTaskRecord], bool] | None = None,
    append_stage: dict[str, Any] | None = None,
    **changes: Any,
) -> MediaTaskRecord | None:
    """Only Redis may authorize dispatch evidence or reconciliation mutations."""
    if not redis_task_store_enabled():
        return None
    try:
        return update_redis_task_record(task_id, changes, append_stage, guard=guard)
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class TaskSummary:
    task_id: str
    submitted_at: float
    capability: str
    state: str
    request_id: str


def index_record(client: Any, record: MediaTaskRecord, expires_at: float) -> None:
    key = record.task_id
    summary = json.dumps([record.submitted_at, record.capability, record.state, record.request_id])
    client.zadd(_ORDER, {key: record.submitted_at})
    client.zadd(_EXPIRY, {key: expires_at})
    client.hset(_SUMMARY, key, summary)
    for name in (_ORDER, _EXPIRY, _SUMMARY):
        client.expire(name, 7 * 86400 + 60)


def backfill_inventory(client: Any, *, rebuild: bool) -> None:
    # Upgrade existing ledgers once. Never overwrite a concurrent worker update.
    for batch in batched(client.scan_iter(match=f"{_KEY_PREFIX}*", count=100), 100):
        keys = batch
        if not rebuild:
            ids = [key.removeprefix(_KEY_PREFIX) for key in keys]
            keys = tuple(key for key, value in zip(keys, client.hmget(_SUMMARY, ids), strict=True) if value is None)
        if not keys:
            continue
        with client.pipeline() as pipe:
            pipe.watch(*keys)
            with client.pipeline(transaction=False) as reader:
                reader.mget(keys)
                for key in keys:
                    reader.pttl(key)
                values, *ttls = reader.execute()
            pipe.multi()
            for value, ttl in zip(values, ttls, strict=True):
                record = decode_record(value)
                if record is not None and ttl > 0:
                    index_record(pipe, record, time.time() + ttl / 1000)
            pipe.execute()
    client.set(_READY, "1", ex=media_task_ttl_sec())


_PRUNE = """
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 128)
for _, id in ipairs(ids) do
    local remaining = redis.call('PTTL', ARGV[2] .. id)
    if remaining > 0 then
        redis.call('ZADD', KEYS[1], ARGV[1] + remaining / 1000, id)
    else
        redis.call('ZREM', KEYS[1], id)
        redis.call('ZREM', KEYS[2], id)
        redis.call('HDEL', KEYS[3], id)
    end
end
return #ids
"""


def inventory_client() -> Any:
    if not redis_task_store_enabled():
        return None
    client = redis_client()
    partial = client.exists(_ORDER, _SUMMARY, _EXPIRY) not in (0, 3)
    if partial or client.get(_READY) != "1":
        backfill_inventory(client, rebuild=partial)
    now = time.time()
    while client.eval(_PRUNE, 3, _EXPIRY, _ORDER, _SUMMARY, now, _KEY_PREFIX) == 128:
        pass
    return client


def inventory_summaries(client: Any) -> list[TaskSummary]:
    return [TaskSummary(key, *json.loads(raw)) for key, raw in client.hgetall(_SUMMARY).items()]


def inventory_page(client: Any, offset: int, limit: int) -> tuple[int, list[str]]:
    with client.pipeline() as pipe:
        pipe.zcard(_ORDER)
        pipe.zrevrange(_ORDER, offset, offset + limit - 1)
        total, ids = pipe.execute()
    return total, ids


def list_task_snapshot() -> tuple[list[MediaTaskRecord], Literal["redis", "memory"]]:
    """Discover previous-boot and worker-only records via bounded SCAN batches.

    Do not merge stale local cache entries into the authoritative Redis inventory.
    On a Redis outage the current process is explicitly reported as partial history.
    """
    if redis_task_store_enabled():
        try:
            client = redis_client()
            records: dict[str, MediaTaskRecord] = {}
            for keys in batched(client.scan_iter(match=f"{_KEY_PREFIX}*", count=100), 100):
                for raw in client.mget(list(keys)):
                    record = decode_record(raw)
                    if record is not None:
                        records[record.task_id] = record
            return list(records.values()), "redis"
        except Exception:
            pass
    with _TASK_LOCK:
        return list(_MEMORY_TASKS.values()), "memory"


def list_task_records() -> list[MediaTaskRecord]:
    return list_task_snapshot()[0]


def task_key(task_id: str) -> str:
    return f"{_KEY_PREFIX}{task_id}"


def request_task_key(request_id: str) -> str:
    return f"{_REQUEST_KEY_PREFIX}{request_id}"


def record_to_dict(record: MediaTaskRecord) -> dict[str, Any]:
    return {
        "task_id": record.task_id,
        "request_id": record.request_id,
        "capability": record.capability,
        "state": record.state,
        "provider_id": record.provider_id,
        "backend_id": record.backend_id,
        "submitted_at": record.submitted_at,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
        "failure_class": record.failure_class,
        "error": record.error.model_dump() if record.error is not None else None,
        "data": public_metadata(record.data) if record.data is not None else None,
        "celery_task_id": record.celery_task_id,
        "payload": public_metadata(record.payload),
        "bot_callback_notified": record.bot_callback_notified,
        "callback_state": record.callback_state,
        "callback_finished_at": record.callback_finished_at,
        "callback_result_code": record.callback_result_code,
        "stages": record.stages,
        "updated_at": record.updated_at,
        "submission_fingerprint": record.submission_fingerprint,
        "dispatch_confirmed_at": record.dispatch_confirmed_at,
        "execution_observed_at": record.execution_observed_at,
        "execution_attempt_id": record.execution_attempt_id,
        "last_progress_at": record.last_progress_at,
        "result_observed": record.result_observed,
    }


MEDIA_STAGES = frozenset({
    "queued",
    "cache_hit",
    "select_song",
    "download",
    "slice",
    "separate",
    "svc",
    "mix",
    "splice",
    "synthesize",
    "load_song",
    "worker",
})
STAGE_FAILURE_CLASSES = {
    "download": "download_failed",
    "slice": "slice_failed",
    "separate": "separation_failed",
    "svc": "svc_failed",
    "mix": "mix_failed",
    "splice": "splice_failed",
    "select_song": "song_selection_failed",
    "load_song": "song_load_failed",
    "synthesize": "synthesis_failed",
}


def normalize_stages(raw: Any) -> list[dict[str, Any]]:
    stages: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return stages
    for item in raw:
        if not isinstance(item, dict):
            continue
        stage = str(item.get("stage") or item.get("name") or "").strip()
        status = str(item.get("status") or "completed").strip()
        if stage not in MEDIA_STAGES or status not in {"started", "completed", "failed"}:
            continue
        try:
            at = float(item.get("at") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(at) or at < 0:
            continue
        detail = item.get("detail")
        safe_detail = stage == "cache_hit" and isinstance(detail, str) and detail in {"full", "chunk", "mix"}
        failure_detail = item.get("failure_detail")
        if not isinstance(failure_detail, str) or status != "failed":
            failure_detail = None
        row = {
            "stage": stage,
            "status": status,
            "at": at,
            "detail": detail if safe_detail else None,
        }
        if failure_detail:
            row["failure_detail"] = failure_detail[:240]
        event_id = item.get("event_id")
        if isinstance(event_id, str) and re.fullmatch(r"[A-Za-z0-9:_-]{1,96}", event_id):
            row["event_id"] = event_id
        failure_class = STAGE_FAILURE_CLASSES.get(stage)
        if status == "failed" and failure_class is not None:
            row["failure_class"] = failure_class
        stages.append(row)
    return stages[-100:]


def choice(value: Any, values: set[str]) -> str | None:
    return value if isinstance(value, str) and value in values else None


def optional_timestamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def record_from_dict(data: dict[str, Any]) -> MediaTaskRecord | None:
    task_id = str(data.get("task_id") or "").strip()
    if not task_id:
        return None
    error_raw = data.get("error")
    error = RuntimeErrorBody.model_validate(error_raw) if isinstance(error_raw, dict) else None
    if error is not None:
        # Historical runtime errors may contain upstream exception text; never re-expose it.
        error.message = "media task failed"
    capability = str(data.get("capability") or "").strip()
    state = str(data.get("state") or "queued")
    if capability not in _MEDIA_CAPABILITIES or state not in {"pending", "queued", "running", *_TERMINAL_STATES}:
        return None
    submitted_at = optional_timestamp(data.get("submitted_at"))
    if submitted_at is None:
        # Without a credible submission timestamp no observation deadline is
        # meaningful. Do not synthesize a new submission on each query.
        return None
    return MediaTaskRecord(
        task_id=task_id,
        request_id=str(data.get("request_id") or ""),
        capability=capability,  # type: ignore[arg-type]
        state=state,
        provider_id=str(data.get("provider_id") or ""),
        backend_id=str(data.get("backend_id") or ""),
        submitted_at=submitted_at,
        started_at=optional_timestamp(data.get("started_at")),
        finished_at=optional_timestamp(data.get("finished_at")),
        failure_class=str(data["failure_class"]) if data.get("failure_class") else None,
        error=error,
        data=public_metadata(data.get("data")) if isinstance(data.get("data"), dict) else None,
        celery_task_id=str(data["celery_task_id"]) if data.get("celery_task_id") else None,
        payload=public_metadata(data.get("payload")),
        bot_callback_notified=bool(data.get("bot_callback_notified")),
        callback_state=choice(data.get("callback_state"), {"acknowledged", "rejected", "unknown"}),
        callback_finished_at=optional_timestamp(data.get("callback_finished_at")),
        callback_result_code=choice(data.get("callback_result_code"), {"ok", "failed", "ignored"}),
        stages=normalize_stages(data.get("stages")),
        updated_at=optional_timestamp(data.get("updated_at")) or submitted_at,
        submission_fingerprint=data.get("submission_fingerprint")
        if isinstance(data.get("submission_fingerprint"), str)
        else None,
        dispatch_confirmed_at=optional_timestamp(data.get("dispatch_confirmed_at")),
        execution_observed_at=optional_timestamp(data.get("execution_observed_at")),
        execution_attempt_id=data["execution_attempt_id"]
        if isinstance(data.get("execution_attempt_id"), str)
        and re.fullmatch(r"[a-f0-9]{32}", data["execution_attempt_id"])
        else None,
        last_progress_at=optional_timestamp(data.get("last_progress_at")),
        result_observed=bool(data.get("result_observed")),
    )


def _write_record(client: Any, record: MediaTaskRecord) -> None:
    payload = json.dumps(record_to_dict(record), ensure_ascii=False)
    ttl = media_task_ttl_sec()
    client.setex(task_key(record.task_id), ttl, payload)
    if record.request_id:
        client.setex(request_task_key(record.request_id), ttl, record.task_id)
    index_record(client, record, time.time() + ttl)


def persist_task_record(record: MediaTaskRecord) -> None:
    if not redis_task_store_enabled():
        return
    try:
        with redis_client().pipeline() as pipe:
            _write_record(pipe, record)
            pipe.execute()
    except Exception:
        return


def reserve_task_record(record: MediaTaskRecord) -> tuple[MediaTaskRecord, bool]:
    """Only a confirmed, atomic shared reservation can authorize dispatch.

    A connection failure or lost transaction reply is deliberately ambiguous:
    do not create a process-local reservation or delete a possibly committed key.
    """
    record.payload = public_metadata(record.payload)
    if not redis_task_store_enabled():
        raise RuntimeError("media task reservation unavailable")
    key = request_task_key(record.request_id)
    for _ in range(5):
        try:  # noqa: PLW0717 - keep the optimistic transaction together
            with redis_client().pipeline() as pipe:
                pipe.watch(key)
                previous_id = pipe.get(key)
                if previous_id:
                    previous = decode_record(pipe.get(task_key(str(previous_id))))
                    if previous is None or previous.request_id != record.request_id:
                        raise RuntimeError("media task reservation unavailable")
                    return previous, False
                pipe.multi()
                _write_record(pipe, record)
                result = pipe.execute()
                if result[:2] != [True, True]:
                    raise RuntimeError("media task reservation unavailable")
            cache_task_record(record)
            return record, True
        except WatchError:
            continue
    raise RuntimeError("media task reservation busy")


def get_record_by_request_id(request_id: str) -> MediaTaskRecord | None:
    request_id = str(request_id or "").strip()
    if not request_id:
        return None
    if redis_task_store_enabled():
        try:
            client = redis_client()
            try:
                raw = client.eval(_GET_RECORD_BY_REQUEST, 1, request_task_key(request_id), _KEY_PREFIX)
            except Exception:
                # Keep compatibility with Redis-compatible services that do not enable scripting.
                task_id = client.get(request_task_key(request_id))
                raw = client.get(task_key(str(task_id))) if task_id else None
            record = decode_record(raw)
            if record is not None and record.request_id == request_id:
                cache_task_record(record)
                return record
            return None
        except Exception:
            pass
    with _TASK_LOCK:
        for record in _MEMORY_TASKS.values():
            if record.request_id == request_id:
                return record
    return None


def _redis_snapshot_by_id(task_id: str) -> MediaTaskRecord | None:
    client = redis_client()
    record = decode_record(client.get(task_key(task_id)))
    if record is None:
        linked_id = client.get(request_task_key(task_id))
        linked = decode_record(client.get(task_key(str(linked_id)))) if linked_id else None
        record = linked if linked is not None and linked.request_id == task_id else None
    if record is not None:
        cache_task_record(record)
    return record


def task_snapshot_by_id(task_id: str) -> tuple[MediaTaskRecord | None, Literal["redis", "memory"]]:
    if redis_task_store_enabled():
        try:
            return _redis_snapshot_by_id(task_id), "redis"
        except Exception:
            pass
    with _TASK_LOCK:
        record = _MEMORY_TASKS.get(task_id)
        if record is None:
            record = next((item for item in _MEMORY_TASKS.values() if item.request_id == task_id), None)
        return record, "memory"


_RECONCILE_LEASE = "media:reconcile:lease"
_RECONCILE_POSITION = "media:reconcile:position"


def reconciliation_batch(quiet_before: float, *, lease: str | None = None) -> list[MediaTaskRecord]:
    """Take up to 16 records under the shared lease, preserving each page's tail.

    The position is stored as one document; advance only after reading the page.
    Even an empty/malformed page progresses its cursor. Each returned candidate
    is an observation only, and a later write revalidates shared execution facts.
    """
    if not redis_task_store_enabled():
        return []
    client = redis_client()
    lease = lease or uuid4().hex
    if not client.set(_RECONCILE_LEASE, lease, nx=True, ex=25):
        return []
    raw_position = client.get(_RECONCILE_POSITION)
    try:
        position = json.loads(raw_position) if raw_position else {}
        cursor = int(position.get("cursor") or 0)
        keys = position.get("pending") or []
        if not isinstance(keys, list):
            raise ValueError("invalid reconciliation position")
    except (TypeError, ValueError, AttributeError):
        cursor, keys = 0, []
    if not keys:
        cursor, keys = client.scan(cursor=cursor, match=f"{_KEY_PREFIX}*", count=64)
    # Bound the amount of Redis response data, even if SCAN's count is exceeded.
    page, remaining = keys[:64], keys[64:]
    records: list[MediaTaskRecord] = []
    for i, raw in enumerate(client.mget(page) if page else []):
        record = decode_record(raw)
        if record is not None and record.state not in _TERMINAL_STATES and record.submitted_at <= quiet_before:
            records.append(record)
            if len(records) >= 16:
                remaining = page[i + 1 :] + remaining
                break
    # Do not overwrite the next owner's cursor if this lease expired during SCAN.
    with client.pipeline() as pipe:
        try:
            pipe.watch(_RECONCILE_LEASE)
            if pipe.get(_RECONCILE_LEASE) != lease:
                return []
            pipe.multi()
            pipe.setex(_RECONCILE_POSITION, 3600, json.dumps({"cursor": cursor, "pending": remaining}))
            pipe.execute()
        except WatchError:
            return []
    return records


def defer_reconciliation(lease: str, task_ids: list[str]) -> None:
    """Preserve candidates not attempted in this bounded sweep."""
    client = redis_client()
    with client.pipeline() as pipe:
        try:
            pipe.watch(_RECONCILE_LEASE, _RECONCILE_POSITION)
            if pipe.get(_RECONCILE_LEASE) != lease:
                return
            position = json.loads(pipe.get(_RECONCILE_POSITION) or "{}")
            position["pending"] = list(
                dict.fromkeys([
                    *(task_key(task_id) for task_id in task_ids),
                    *(position.get("pending") or []),
                ])
            )
            pipe.multi()
            pipe.setex(_RECONCILE_POSITION, 3600, json.dumps(position))
            pipe.execute()
        except WatchError:
            return


def load_task_record_from_redis(task_id: str) -> MediaTaskRecord | None:
    if not redis_task_store_enabled():
        return None
    try:
        raw = redis_client().get(task_key(task_id))
        if not raw:
            return None
        return decode_record(raw)
    except Exception:
        return None
