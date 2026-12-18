from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from ulid import ULID

from app.core.celery import (
    celery_app,
    celery_task_package_enabled,
    require_celery_task_package,
    resolve_celery_queue_for_task,
)
from app.core.config import settings
from app.core.logger import logger
from app.media.execution import MediaSubmissionConflictError, elapsed_media_ms, reserve_execution_submission
from app.media.health import aggregate_media_task_runtime_health
from app.media.services.media_task_callback import notify_sing_media_task_failed
from app.media.store import (
    MediaTaskRecord,
    clear_media_task_store,
    get_record,
    list_task_snapshot,
    public_metadata,
    reconciliation_batch,
    task_snapshot_by_id,
    update_task_record,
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

_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


def clear_media_task_runtime() -> None:
    clear_media_task_store()


def media_task_runtime_status() -> MediaTaskRuntimeStatus:
    records, data_source = list_task_snapshot()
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


def submit_media_task(body: MediaTaskSubmitRequest) -> MediaTaskSubmitResponse:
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
    )
    args = parsed_payload.model_dump()
    args["sing_length"] = args["sing_length"] or settings.sing_length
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
                retryable=True,
            ),
        )
    if not created:
        if record.state == "failed":
            return failed_submit_response(record)
        if record.celery_task_id is None and record.state not in {"running", "succeeded"}:
            return MediaTaskSubmitResponse(
                request_id=record.request_id,
                result_state="failed",
                capability=record.capability,
                error=RuntimeErrorBody(
                    code="dispatch_unknown",
                    message="task reserved but dispatch not confirmed",
                    failure_class="internal_error",
                    retryable=False,
                ),
            )
        return MediaTaskSubmitResponse(
            request_id=record.request_id,
            result_state="accepted",
            capability=record.capability,
            task_id=record.task_id,
            provider_id=record.provider_id,
            backend_id=record.backend_id,
            data={"state": record.state},
        )

    try:
        dispatch_sing_task(record, body)
    except Exception:
        mark_task_failed(
            record,
            code="task_dispatch_failed",
            message="task dispatch failed",
            failure_class="internal_error",
            retryable=False,
            notify_bot=True,
        )
        return failed_submit_response(record)

    refreshed = get_record(task_id)
    if refreshed is None:
        return MediaTaskSubmitResponse(
            request_id=body.request_id,
            result_state="failed",
            capability=body.capability,
            error=RuntimeErrorBody(
                code="task_missing",
                message="task record missing after dispatch",
                retryable=False,
                failure_class="internal_error",
            ),
        )
    return MediaTaskSubmitResponse(
        request_id=body.request_id,
        result_state="accepted",
        capability=body.capability,
        task_id=refreshed.task_id,
        provider_id=refreshed.provider_id,
        backend_id=refreshed.backend_id,
        data={"state": refreshed.state},
    )


def provider_backend_for_capability(
    capability: MediaCapabilityId,
) -> tuple[str, str]:
    if capability == "media.sing":
        return "sing-worker", "sing-local"
    msg = f"unsupported capability: {capability}"
    raise ValueError(msg)


def mark_task_running(record: MediaTaskRecord) -> None:
    now = time.time()
    update_task_record(
        record.task_id,
        state="running",
        started_at=record.started_at or now,
    )


def mark_task_failed(
    record: MediaTaskRecord,
    *,
    code: str,
    message: str,
    failure_class: str,
    retryable: bool,
    notify_bot: bool = False,
) -> None:
    now = time.time()
    error = RuntimeErrorBody(
        code=code,
        message=message,
        retryable=retryable,
        failure_class=failure_class,  # type: ignore[arg-type]
    )
    update_task_record(
        record.task_id,
        state="failed",
        finished_at=now,
        failure_class=failure_class,
        error=error,
    )
    if not notify_bot:
        return
    refreshed = get_record(record.task_id)
    if refreshed is not None and refreshed.capability == "media.sing":
        schedule_sing_failure_callback(refreshed)


def schedule_sing_failure_callback(record: MediaTaskRecord) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(notify_sing_media_task_failed(record))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def mark_task_succeeded(record: MediaTaskRecord, *, data: dict[str, Any] | None = None) -> None:
    now = time.time()
    update_task_record(
        record.task_id,
        state="succeeded",
        finished_at=now,
        data=data,
        error=None,
        failure_class=None,
    )


def failed_submit_response(record: MediaTaskRecord) -> MediaTaskSubmitResponse:
    refreshed = get_record(record.task_id)
    error = (
        refreshed.error
        if refreshed and refreshed.error
        else RuntimeErrorBody(
            code="task_failed",
            message="task failed",
            retryable=False,
            failure_class="task_failed",
        )
    )
    return MediaTaskSubmitResponse(
        request_id=record.request_id,
        result_state="failed",
        capability=record.capability,
        task_id=record.task_id,
        provider_id=record.provider_id,
        backend_id=record.backend_id,
        error=error,
    )


def task_status_from_record(
    record: MediaTaskRecord, *, data_source: Literal["redis", "memory"] | None = None
) -> MediaTaskStatus:
    queue_wait_ms = elapsed_media_ms(record.submitted_at, record.started_at)
    task_runtime_ms = elapsed_media_ms(record.started_at, record.finished_at)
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
    records, data_source = list_task_snapshot()
    scoped = [
        record
        for record in records
        if (capability is None or record.capability == capability)
        and (state is None or record.state == state)
        and (request_id is None or record.request_id == request_id)
        and (submitted_after is None or record.submitted_at >= submitted_after)
        and (submitted_before is None or record.submitted_at <= submitted_before)
    ]
    scoped.sort(key=lambda record: (record.submitted_at, record.task_id), reverse=True)
    items = [task_status_from_record(record, data_source=data_source) for record in scoped[offset : offset + limit]]
    return MediaTaskListResponse(
        total=len(scoped),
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
            parsed.speaker,
            parsed.song_id,
            length,
            parsed.chunk_index,
            parsed.key,
        ),
        queue=resolve_celery_queue_for_task("sing"),
    )
    update_task_record(record.task_id, celery_task_id=str(celery_result.id))
    logger.info("media task {} queued sing celery={}", record.task_id, celery_result.id)


async def reconcile_media_tasks_periodically() -> None:
    while True:
        try:
            batch = await asyncio.to_thread(reconciliation_batch, time.time() - 60)
            for record in batch:
                await asyncio.to_thread(refresh_sing_task_state, record)
        except Exception as exc:
            logger.debug("media task reconciliation unavailable: {}", type(exc).__name__)
        await asyncio.sleep(30)


def refresh_sing_task_state(record: MediaTaskRecord) -> None:
    if record.state in {"succeeded", "failed", "cancelled", "timeout"}:
        return
    if not record.celery_task_id:
        return
    try:
        async_result = celery_app.AsyncResult(record.celery_task_id)
        state = str(async_result.state or "").upper()
    except Exception:
        return
    if state == "STARTED":
        if record.state != "running":
            update_task_record(record.task_id, state="running")
        return
    if state == "SUCCESS":
        try:
            result_ok = async_result.result
        except Exception:
            return
        if result_ok is False:
            mark_task_failed(
                record,
                code="sing_task_failed",
                message="sing task failed",
                failure_class="task_failed",
                retryable=False,
            )
            return
        if result_ok is True:
            mark_task_succeeded(record, data={"celery_task_id": record.celery_task_id})
        return
    if state == "REVOKED":
        update_task_record(record.task_id, state="cancelled", finished_at=time.time())
        return
    if state == "FAILURE":
        message = "media task failed"
        mark_task_failed(
            record,
            code="media_task_failed",
            message=message,
            failure_class="task_failed",
            retryable=False,
        )
