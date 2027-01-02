from __future__ import annotations

import json
import time
from itertools import batched
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable

from redis.exceptions import WatchError

from app.core.config import settings
from app.core.redis_client import ping_redis_sync, redis_client
from app.media.store_codec import (
    MEDIA_STAGES,  # noqa: F401
    STAGE_FAILURE_CLASSES,  # noqa: F401
    MediaCapabilityId,  # noqa: F401
    MediaTaskRecord,
    TaskSummary,
    choice,  # noqa: F401
    decode_record,
    normalize_stages,  # noqa: F401
    optional_timestamp,  # noqa: F401
    public_metadata,
    record_from_dict,  # noqa: F401
    record_to_dict,
)
from app.media.store_codec import (
    TERMINAL_STATES as _TERMINAL_STATES,
)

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
_GET_RECORD_BY_REQUEST = """
local task_id = redis.call('GET', KEYS[1])
if not task_id then
    return nil
end
return redis.call('GET', ARGV[1] .. task_id)
"""
_CALLBACK_FIELDS = frozenset({
    "callback_state",
    "callback_result_code",
    "bot_callback_notified",
    "callback_finished_at",
})


def media_task_ttl_sec() -> int:
    raw = int(getattr(settings, "media_task_ttl_sec", _DEFAULT_TTL_SEC) or _DEFAULT_TTL_SEC)
    return max(300, min(raw, 7 * 86_400))


def redis_task_store_enabled() -> bool:
    return ping_redis_sync()


def clear_media_task_store() -> None:
    with _TASK_LOCK:
        _MEMORY_TASKS.clear()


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
