from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from itertools import batched
from threading import Lock
from typing import Any, Literal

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
_DEFAULT_TTL_SEC = 604_800
_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "timeout"})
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


def apply_task_changes(record: MediaTaskRecord, changes: dict[str, Any], stage: dict[str, Any] | None) -> None:
    changes = dict(changes)
    if record.state in _TERMINAL_STATES:
        # Terminal execution results cannot be reopened by a late stage, queue
        # response or stale polling result. Callback delivery remains independent.
        changes = {key: value for key, value in changes.items() if key in _CALLBACK_FIELDS}
        stage = None
    elif record.state == "running" and changes.get("state") in {"queued", "pending"}:
        changes.pop("state")
    if record.callback_state == "acknowledged" and changes.get("callback_state") != "acknowledged":
        changes = {key: value for key, value in changes.items() if key not in _CALLBACK_FIELDS}
    if record.started_at is not None:
        changes.pop("started_at", None)
    if "updated_at" in changes:
        changes["updated_at"] = max(record.updated_at, changes["updated_at"])
    if stage is not None:
        event_id = stage.get("event_id")
        last = record.stages[-1] if record.stages else None
        if event_id:
            duplicate = any(item.get("event_id") == event_id for item in record.stages)
        else:
            duplicate = last is not None and all(
                last.get(key) == stage.get(key) for key in ("stage", "status", "detail")
            )
        if not duplicate:
            record.stages = sorted([*record.stages, stage], key=lambda item: item.get("at", 0))[-100:]
    for key, value in changes.items():
        setattr(record, key, value)


def update_redis_task_record(
    task_id: str, changes: dict[str, Any], append_stage: dict[str, Any] | None
) -> MediaTaskRecord | None:
    client = redis_client()
    for _ in range(5):
        try:
            with client.pipeline() as pipe:
                record = apply_redis_transaction(pipe, task_id, changes, append_stage)
            if record is not None:
                cache_task_record(record)
            return record
        except WatchError:
            continue
    # Never replace a newer persisted record with an outdated memory copy.
    return None


def apply_redis_transaction(
    pipe: Any, task_id: str, changes: dict[str, Any], append_stage: dict[str, Any] | None
) -> MediaTaskRecord | None:
    pipe.watch(task_key(task_id))
    record = decode_record(pipe.get(task_key(task_id)))
    if record is None:
        return None
    apply_task_changes(record, changes, append_stage)
    pipe.multi()
    _write_record(pipe, record)
    pipe.execute()
    return record


def update_task_record(
    task_id: str, *, append_stage: dict[str, Any] | None = None, **changes: Any
) -> MediaTaskRecord | None:
    if redis_task_store_enabled():
        try:
            return update_redis_task_record(task_id, changes, append_stage)
        except Exception:
            pass
    with _TASK_LOCK:
        record = _MEMORY_TASKS.get(task_id)
        if record is not None:
            apply_task_changes(record, changes, append_stage)
        return record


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
})
STAGE_FAILURE_CLASSES = {
    "download": "download_failed",
    "separate": "separation_failed",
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
        row = {"stage": stage, "status": status, "at": at, "detail": detail if safe_detail else None}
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
    submitted_at = float(data.get("submitted_at") or time.time())
    return MediaTaskRecord(
        task_id=task_id,
        request_id=str(data.get("request_id") or ""),
        capability=capability,  # type: ignore[arg-type]
        state=state,
        provider_id=str(data.get("provider_id") or ""),
        backend_id=str(data.get("backend_id") or ""),
        submitted_at=submitted_at,
        started_at=float(data["started_at"]) if data.get("started_at") is not None else None,
        finished_at=float(data["finished_at"]) if data.get("finished_at") is not None else None,
        failure_class=str(data["failure_class"]) if data.get("failure_class") else None,
        error=error,
        data=public_metadata(data.get("data")) if isinstance(data.get("data"), dict) else None,
        celery_task_id=str(data["celery_task_id"]) if data.get("celery_task_id") else None,
        payload=public_metadata(data.get("payload")),
        bot_callback_notified=bool(data.get("bot_callback_notified")),
        callback_state=choice(data.get("callback_state"), {"acknowledged", "rejected", "unknown"}),
        callback_finished_at=float(data["callback_finished_at"])
        if data.get("callback_finished_at") is not None
        else None,
        callback_result_code=choice(data.get("callback_result_code"), {"ok", "failed", "ignored"}),
        stages=normalize_stages(data.get("stages")),
        updated_at=float(data.get("updated_at") or submitted_at),
        submission_fingerprint=data.get("submission_fingerprint")
        if isinstance(data.get("submission_fingerprint"), str)
        else None,
    )


def _write_record(client: Any, record: MediaTaskRecord) -> None:
    payload = json.dumps(record_to_dict(record), ensure_ascii=False)
    ttl = media_task_ttl_sec()
    client.setex(task_key(record.task_id), ttl, payload)
    if record.request_id:
        client.setex(request_task_key(record.request_id), ttl, record.task_id)


def persist_task_record(record: MediaTaskRecord) -> None:
    if not redis_task_store_enabled():
        return
    try:
        _write_record(redis_client(), record)
    except Exception:
        return


def reserve_task_record(record: MediaTaskRecord) -> tuple[MediaTaskRecord, bool]:
    """Reserve the request before dispatch; check and write the index atomically."""
    record.payload = public_metadata(record.payload)
    if redis_task_store_enabled():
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
                    pipe.execute()
                cache_task_record(record)
                return record, True
            except WatchError:
                continue
        raise RuntimeError("media task reservation busy")
    with _TASK_LOCK:
        for previous in _MEMORY_TASKS.values():
            if previous.request_id == record.request_id:
                return previous, False
        _MEMORY_TASKS[record.task_id] = record
        return record, True


def get_record_by_request_id(request_id: str) -> MediaTaskRecord | None:
    request_id = str(request_id or "").strip()
    if not request_id:
        return None
    if redis_task_store_enabled():
        try:
            task_id = redis_client().get(request_task_key(request_id))
            return get_record(str(task_id)) if task_id else None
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


def reconciliation_batch(quiet_before: float) -> list[MediaTaskRecord]:
    """Take one Redis page under an expiring lease; never consult memory as authority."""
    if not redis_task_store_enabled():
        return []
    client = redis_client()
    if not client.set("media:reconcile:lease", "1", nx=True, ex=25):
        return []
    cursor = int(client.get("media:reconcile:cursor") or 0)
    next_cursor, keys = client.scan(cursor=cursor, match=f"{_KEY_PREFIX}*", count=64)
    client.setex("media:reconcile:cursor", 600, next_cursor)
    records = []
    for raw in client.mget(keys) if keys else []:
        record = decode_record(raw)
        if (
            record
            and record.state not in _TERMINAL_STATES
            and record.celery_task_id
            and record.updated_at <= quiet_before
        ):
            records.append(record)
            if len(records) >= 16:
                break
    return records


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
