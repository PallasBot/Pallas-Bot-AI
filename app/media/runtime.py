from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from billiard.exceptions import WorkerLostError

if TYPE_CHECKING:
    from collections.abc import Callable

from ulid import ULID

from app.core.celery import (
    celery_app,
    celery_task_package_enabled,
    require_celery_task_package,
    resolve_celery_queue_for_task,
)
from app.core.config import settings
from app.core.logger import logger, short_log_id
from app.media.execution import (
    MediaSubmissionConflictError,
    attach_celery_task,
    dispatch_is_confirmed,
    elapsed_media_ms,
    reserve_execution_submission,
)
from app.media.health import aggregate_media_task_runtime_health
from app.media.models import resolve_sing_speaker
from app.media.store import (
    MediaTaskRecord,
    TaskSummary,
    clear_media_task_store,
    decode_record,
    defer_reconciliation,
    inventory_client,
    inventory_page,
    inventory_summaries,
    list_task_snapshot,
    load_task_record_from_redis,
    media_task_ttl_sec,
    public_metadata,
    reconciliation_batch,
    task_key,
    task_snapshot_by_id,
    update_shared_task_record,
)
from app.schemas.media_task_api import (
    MediaCapabilityId,
    MediaTaskCapabilityRuntime,
    MediaTaskListResponse,
    MediaTaskRuntimeStatus,
    MediaTaskStatus,
    MediaTaskSubmitRequest,
    MediaTaskSubmitResponse,
    SingTaskPayload,
    TaskState,
    parse_media_task_payload,
)
from app.schemas.runtime_api import RuntimeErrorBody

_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "timeout"})
_RECONCILE_LOG_STATE = {"last_at": float("-inf")}
_STATUS_LOCK = Lock()


@dataclass
class RuntimeCache:
    expires: float = 0
    status: MediaTaskRuntimeStatus | None = None


_STATUS = RuntimeCache()


def clear_media_task_runtime() -> None:
    with _STATUS_LOCK:
        _STATUS.status = None
    clear_media_task_store()


def media_task_runtime_status() -> MediaTaskRuntimeStatus:
    with _STATUS_LOCK:
        if _STATUS.status is not None and time.monotonic() < _STATUS.expires:
            return _STATUS.status
        try:
            client = inventory_client()
            if client is not None:
                status = summarize_tasks(inventory_summaries(client), "redis")
                _STATUS.status = status
                _STATUS.expires = time.monotonic() + 3
                return status
        except Exception as exc:
            log_reconcile_error(exc)
    records, data_source = list_task_snapshot()
    return summarize_tasks(records, data_source)


def summarize_tasks(
    records: list[MediaTaskRecord] | list[TaskSummary], data_source: Literal["memory", "redis"]
) -> MediaTaskRuntimeStatus:
    queue_states = {"pending", "queued"}
    active_states = {"running"}
    state_counts: dict[str, int] = {}
    by_capability: dict[str, dict[str, int]] = {}
    for record in records:
        state_counts[record.state] = state_counts.get(record.state, 0) + 1
        bucket = by_capability.setdefault(
            record.capability,
            {"queue_depth": 0, "active_tasks": 0},
        )
        if record.state in queue_states:
            bucket["queue_depth"] += 1
        if record.state in active_states:
            bucket["active_tasks"] += 1
    capabilities: list[MediaTaskCapabilityRuntime] = []
    sing_enabled = celery_task_package_enabled("sing")
    for capability, stats in sorted(by_capability.items()):
        cap_health = "healthy"
        if capability == "media.sing" and not sing_enabled:
            cap_health = "degraded"
        elif stats["queue_depth"] > 5 or stats["active_tasks"] > 3:
            cap_health = "degraded"
        capabilities.append(
            MediaTaskCapabilityRuntime(
                capability=capability,  # type: ignore[arg-type]
                queue_depth=stats["queue_depth"],
                active_tasks=stats["active_tasks"],
                health_state=cap_health,
            )
        )
    queue_depth = sum(item.queue_depth for item in capabilities)
    active_tasks = sum(item.active_tasks for item in capabilities)
    runtime_health = aggregate_media_task_runtime_health(
        queue_depth=queue_depth,
        active_tasks=active_tasks,
        sing_package_enabled=celery_task_package_enabled("sing"),
    )
    return MediaTaskRuntimeStatus(
        sampled_at=time.time() if data_source == "redis" else None,
        queue_depth=queue_depth,
        active_tasks=active_tasks,
        total_tasks=len(records),
        data_source=data_source,
        state_counts=state_counts,
        capabilities=capabilities,
        health_state=runtime_health["health_state"],
        degraded_state=runtime_health["degraded_state"],
        circuit_state=runtime_health["circuit_state"],
        recent_failure_class=runtime_health["recent_failure_class"],
    )


def get_media_task(task_id: str) -> MediaTaskStatus | None:
    record, source = task_snapshot_by_id(task_id)
    if record is None:
        return None
    return task_status_from_record(record, data_source=source)


def submit_media_task(
    body: MediaTaskSubmitRequest, *, on_dispatched: Callable[[], None] | None = None
) -> MediaTaskSubmitResponse:
    try:
        parsed_payload = parse_media_task_payload(body.capability, body.payload)
    except Exception:
        return MediaTaskSubmitResponse(
            request_id=body.request_id,
            result_state="failed",
            capability=body.capability,
            error=RuntimeErrorBody(
                code="invalid_payload",
                message="invalid task payload",
                retryable=False,
                failure_class="invalid_upstream_response",
            ),
        )

    provider_id, backend_id = provider_backend_for_capability(body.capability)

    task_id = str(ULID())
    now = time.time()
    record = MediaTaskRecord(
        task_id=task_id,
        request_id=body.request_id,
        capability=body.capability,
        state="queued",
        provider_id=provider_id,
        backend_id=backend_id,
        submitted_at=now,
        payload=public_metadata(parsed_payload.model_dump()),
        updated_at=now,
    )
    args = parsed_payload.model_dump()
    args["sing_length"] = args["sing_length"] or settings.sing_length
    args["speaker"] = resolve_sing_speaker(args["speaker"])
    try:
        record, created = reserve_execution_submission(record, arguments=args)
    except MediaSubmissionConflictError:
        return MediaTaskSubmitResponse(
            request_id=body.request_id,
            result_state="failed",
            capability=body.capability,
            error=RuntimeErrorBody(
                code="request_id_conflict", message="request ID conflict", failure_class="invalid_upstream_response"
            ),
        )
    except Exception:
        return MediaTaskSubmitResponse(
            request_id=body.request_id,
            result_state="failed",
            capability=body.capability,
            error=RuntimeErrorBody(
                code="reservation_unavailable",
                message="task reservation unavailable",
                failure_class="internal_error",
                retryable=False,
            ),
        )
    if not created:
        return existing_submit_response(record)

    try:
        dispatch_sing_task(record, body)
    except Exception:
        # Publishing can raise after broker acceptance. Preserve the reservation
        # and existing task binding; never auto-send failure or republish.
        return dispatch_unknown_response(record)

    refreshed = load_task_record_from_redis(task_id)
    if refreshed is None or not dispatch_is_confirmed(refreshed):
        return dispatch_unknown_response(record)
    if on_dispatched is not None:
        on_dispatched()
    return existing_submit_response(refreshed)


def dispatch_unknown_response(record: MediaTaskRecord) -> MediaTaskSubmitResponse:
    return MediaTaskSubmitResponse(
        request_id=record.request_id,
        result_state="failed",
        capability=record.capability,
        task_id=record.task_id,
        error=RuntimeErrorBody(
            code="dispatch_unknown",
            message="task reserved but dispatch not confirmed",
            failure_class="internal_error",
            retryable=False,
        ),
    )


def existing_submit_response(record: MediaTaskRecord) -> MediaTaskSubmitResponse:
    if record.state in {"failed", "cancelled", "timeout"}:
        return failed_submit_response(record)
    if not dispatch_is_confirmed(record):
        return dispatch_unknown_response(record)
    return MediaTaskSubmitResponse(
        request_id=record.request_id,
        result_state="accepted",
        capability=record.capability,
        task_id=record.task_id,
        provider_id=record.provider_id,
        backend_id=record.backend_id,
        data={"state": record.state},
    )


def provider_backend_for_capability(
    capability: MediaCapabilityId,
) -> tuple[str, str]:
    if capability == "media.sing":
        return "sing-worker", "sing-local"
    msg = f"unsupported capability: {capability}"
    raise ValueError(msg)


def failed_submit_response(record: MediaTaskRecord) -> MediaTaskSubmitResponse:
    error = record.error or RuntimeErrorBody(
        code="timeout" if record.state == "timeout" else "task_terminal",
        message="existing media task is terminal",
        retryable=False,
        failure_class="timeout" if record.state == "timeout" else "task_failed",
    )
    return MediaTaskSubmitResponse(
        request_id=record.request_id,
        result_state="failed",
        capability=record.capability,
        task_id=record.task_id,
        provider_id=record.provider_id,
        backend_id=record.backend_id,
        data={"state": record.state},
        error=error,
    )


def task_status_from_record(
    record: MediaTaskRecord, *, data_source: Literal["redis", "memory"] | None = None
) -> MediaTaskStatus:
    queue_wait_ms = elapsed_media_ms(record.submitted_at, record.started_at)
    task_runtime_ms = (
        elapsed_media_ms(record.started_at, record.finished_at)
        if record.state in {"succeeded", "failed"} and not record.result_observed
        else None
    )
    return MediaTaskStatus(
        task_id=record.task_id,
        request_id=record.request_id,
        capability=record.capability,
        state=record.state,  # type: ignore[arg-type]
        provider_id=record.provider_id,
        backend_id=record.backend_id,
        submitted_at=record.submitted_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        queue_wait_ms=queue_wait_ms,
        task_runtime_ms=task_runtime_ms,
        failure_class=record.failure_class,
        error=record.error,
        data=record.data,
        stages=record.stages,
        metadata=public_metadata(record.payload),
        data_source=data_source,
        callback_state=record.callback_state,  # type: ignore[arg-type]
        callback_finished_at=record.callback_finished_at,
        callback_result_code=record.callback_result_code,  # type: ignore[arg-type]
    )


def list_media_tasks(
    *,
    capability: MediaCapabilityId | None = None,
    state: TaskState | None = None,
    request_id: str | None = None,
    submitted_after: float | None = None,
    submitted_before: float | None = None,
    offset: int = 0,
    limit: int = 50,
) -> MediaTaskListResponse:
    def matches(record: MediaTaskRecord | TaskSummary) -> bool:
        return (
            (capability is None or record.capability == capability)
            and (state is None or record.state == state)
            and (request_id is None or record.request_id == request_id)
            and (submitted_after is None or record.submitted_at >= submitted_after)
            and (submitted_before is None or record.submitted_at <= submitted_before)
        )

    try:
        client = inventory_client()
        if client is not None:
            if all(value is None for value in (capability, state, request_id, submitted_after, submitted_before)):
                total, ids = inventory_page(client, offset, limit)
            else:
                summaries = [row for row in inventory_summaries(client) if matches(row)]
                summaries.sort(key=lambda row: (row.submitted_at, row.task_id), reverse=True)
                total = len(summaries)
                ids = [row.task_id for row in summaries[offset : offset + limit]]
            raw = client.mget([task_key(key) for key in ids]) if ids else []
            page = [record for value in raw if (record := decode_record(value)) is not None and matches(record)]
            if len(page) == len(ids):
                return task_page(page, total, offset, limit, "redis")
    except Exception as exc:
        log_reconcile_error(exc)
    records, data_source = list_task_snapshot()
    scoped = [record for record in records if matches(record)]
    scoped.sort(key=lambda record: (record.submitted_at, record.task_id), reverse=True)
    return task_page(scoped[offset : offset + limit], len(scoped), offset, limit, data_source)


def task_page(
    page: list[MediaTaskRecord], total: int, offset: int, limit: int, data_source: Literal["redis", "memory"]
) -> MediaTaskListResponse:
    items = [task_status_from_record(record, data_source=data_source) for record in page]
    return MediaTaskListResponse(
        total=total,
        count=len(items),
        offset=offset,
        limit=limit,
        items=items,
        data_source=data_source,
    )


def dispatch_sing_task(record: MediaTaskRecord, body: MediaTaskSubmitRequest) -> None:
    from app.workers.sing import sing_task  # noqa: PLC0415 — 避免 API 启动强依赖 sing 可选包

    require_celery_task_package("sing")
    parsed = parse_media_task_payload("media.sing", body.payload)
    assert isinstance(parsed, SingTaskPayload)
    length = parsed.sing_length if parsed.sing_length and parsed.sing_length > 0 else settings.sing_length
    celery_result = sing_task.apply_async(
        args=(
            body.request_id,
            resolve_sing_speaker(parsed.speaker),
            parsed.song_id,
            length,
            parsed.chunk_index,
            parsed.key,
        ),
        queue=resolve_celery_queue_for_task("sing"),
        retry=False,
        argsrepr="(<redacted>)",
    )
    if attach_celery_task(record, str(celery_result.id)) is None:
        raise RuntimeError("media task dispatch unconfirmed")
    logger.info("media task {} queued sing celery={}", short_log_id(record.task_id), short_log_id(celery_result.id))


def observation_timeouts() -> tuple[int, int, int, int]:
    """Effective reservation, queue, idle and total observation budgets (seconds).

    Threads do not guarantee Celery hard-limit enforcement. Include the maximum
    supported silent inference/GPU-lock interval and grace; allow longer total
    execution with real stages. An unusually short history TTL caps inactivity
    deadlines so a sweep has a chance to record a terminal observation.
    """
    retained_budget = max(60, media_task_ttl_sec() - 120)
    idle = settings.media_task_execution_idle_timeout_sec
    if idle is None:
        idle = (
            int(
                max(
                    settings.celery_task_time_limit,
                    settings.svc_inference_timeout,
                    settings.media_subprocess_timeout,
                    settings.gpu_lock_wait_timeout,
                    settings.gpu_lock_max_hold,
                )
            )
            + settings.media_task_observation_grace_sec
        )
    total = settings.media_task_execution_timeout_sec or max(idle * 2, int(settings.celery_task_time_limit))
    return (
        min(settings.media_task_reservation_timeout_sec, retained_budget),
        min(settings.media_task_queue_timeout_sec, retained_budget),
        min(idle, retained_budget),
        total,
    )


def execution_start_evidence(record: MediaTaskRecord) -> float | None:
    worker_stages = [stage["at"] for stage in record.stages if stage["stage"] != "queued"]
    facts = [record.started_at, record.execution_observed_at, *worker_stages]
    values = [value for value in facts if value is not None]
    if values:
        return min(values)
    return record.submitted_at if record.state == "running" else None


def observation_timeout_code(record: MediaTaskRecord, now: float) -> str | None:
    if record.state in _TERMINAL_STATES:
        return None
    reserved, queued, idle, total = observation_timeouts()
    started = execution_start_evidence(record)
    if started is not None:
        last = max(
            started,
            record.last_progress_at or started,
            *(stage["at"] for stage in record.stages if stage["stage"] != "queued"),
        )
        return "execution_timeout" if now >= min(last + idle, started + total) else None
    if dispatch_is_confirmed(record):
        queued_at = record.dispatch_confirmed_at
        if queued_at is None:
            queued_at = next(
                (stage["at"] for stage in record.stages if stage["stage"] == "queued"), record.submitted_at
            )
        return "queue_timeout" if now >= queued_at + queued else None
    return "dispatch_unconfirmed_timeout" if now >= record.submitted_at + reserved else None


def observation_evidence(record: MediaTaskRecord) -> tuple[Any, ...]:
    return (
        record.request_id,
        record.capability,
        record.state,
        record.celery_task_id,
        record.dispatch_confirmed_at,
        record.started_at,
        record.execution_observed_at,
        record.execution_attempt_id,
        record.last_progress_at,
        record.stages,
    )


def timeout_task_if_due(record: MediaTaskRecord, *, now: float) -> None:
    code = observation_timeout_code(record, now)
    if code is None:
        return
    before = observation_evidence(record)
    update_shared_task_record(
        record.task_id,
        guard=lambda current: observation_evidence(current) == before
        and observation_timeout_code(current, now) == code,
        state="timeout",
        failure_class="timeout",
        error=RuntimeErrorBody(code=code, message="media task observation timed out", failure_class="timeout"),
        finished_at=now,
        result_observed=True,
    )


def reconcile_result(record: MediaTaskRecord, state: str, result: Any, *, now: float) -> bool:
    """Consume only known Celery result contracts. A TTS SUCCESS/None is ambiguous."""
    before = observation_evidence(record)

    def guard(current: MediaTaskRecord) -> bool:
        return current.state not in _TERMINAL_STATES and observation_evidence(current) == before

    if state == "STARTED":
        if execution_start_evidence(record) is None:
            # A poll can prove execution started, but cannot time the actual start.
            update_shared_task_record(record.task_id, guard=guard, state="running", execution_observed_at=now)
            return True
        return False  # repeated STARTED observations are not heartbeats
    if state == "SUCCESS" and record.capability in {"media.sing", "media.play", "media.request"}:
        if result is True:
            update_shared_task_record(
                record.task_id,
                guard=guard,
                state="succeeded",
                finished_at=now,
                result_observed=True,
                data={"celery_task_id": record.celery_task_id},
            )
            return True
        if result is not False:
            return False
        state = "FAILURE"
    if state == "REVOKED":
        update_shared_task_record(record.task_id, guard=guard, state="cancelled", finished_at=now, result_observed=True)
        return True
    if state == "FAILURE":
        failure_class = "worker_lost" if isinstance(result, WorkerLostError) else "task_failed"
        update_shared_task_record(
            record.task_id,
            guard=guard,
            state="failed",
            finished_at=now,
            failure_class=failure_class,
            error=RuntimeErrorBody(code=failure_class, message="media task failed", failure_class="task_failed"),
            result_observed=True,
        )
        return True
    return False


def refresh_sing_task_state(record: MediaTaskRecord, *, now: float | None = None) -> None:
    # Refresh the shared record first; no memory snapshots authorize terminal writes.
    current = load_task_record_from_redis(record.task_id)
    if current is None or current.state in _TERMINAL_STATES:
        return
    now = time.time() if now is None else now
    if current.celery_task_id:
        try:
            async_result = celery_app.AsyncResult(current.celery_task_id)
            state = str(async_result.state or "").upper()
            result = async_result.result if state in {"SUCCESS", "FAILURE"} else None
        except Exception:
            # Unknown or unavailable result is not evidence of failure.
            pass
        else:
            if reconcile_result(current, state, result, now=now):
                return
    timeout_task_if_due(current, now=now)


def log_reconcile_error(exc: Exception) -> None:
    now = time.monotonic()
    if now - _RECONCILE_LOG_STATE["last_at"] >= 60:
        _RECONCILE_LOG_STATE["last_at"] = now
        logger.debug("media task reconciliation unavailable: {}", type(exc).__name__)


def reconcile_media_tasks_once() -> None:
    lease = uuid4().hex
    deadline = time.monotonic() + 18
    batch = reconciliation_batch(time.time() - 60, lease=lease)
    for i, record in enumerate(batch):
        if time.monotonic() >= deadline:
            defer_reconciliation(lease, [item.task_id for item in batch[i:]])
            return
        try:
            refresh_sing_task_state(record)
        except Exception as exc:
            log_reconcile_error(exc)


async def reconcile_media_tasks_periodically() -> None:
    while True:
        try:
            await asyncio.to_thread(reconcile_media_tasks_once)
        except Exception as exc:
            log_reconcile_error(exc)
        await asyncio.sleep(30)
