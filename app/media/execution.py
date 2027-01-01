"""媒体任务执行跟踪：统一记录直接端点任务，并向 Bot 推送阶段进度。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import time
from contextvars import ContextVar
from threading import Lock
from typing import Any
from uuid import uuid4

import httpx
from ulid import ULID

from app.core.config import settings
from app.core.logger import log_id_suffix, logger
from app.media.store import (
    STAGE_FAILURE_CLASSES,
    MediaCapabilityId,
    MediaTaskRecord,
    cache_task_record,
    get_record_by_request_id,
    normalize_stages,
    public_metadata,
    reserve_task_record,
    task_snapshot_by_id,
    update_shared_task_record,
    update_task_record,
)

PROGRESS_PATH = "/pallas/api/internal/media-tasks/{request_id}/progress"
_PROGRESS_TIMEOUT_SEC = 2.0
_PROGRESS_CIRCUIT_SEC = 30.0
_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "timeout"})
_PROVIDER_BACKENDS: dict[str, tuple[str, str]] = {
    "media.sing": ("sing-worker", "sing-local"),
    "media.tts": ("tts-worker", "tts-local"),
    "media.play": ("fast-worker", "play-local"),
    "media.request": ("fast-worker", "request-local"),
    "media.draw": ("draw-worker", "draw-local"),
}
_PROGRESS_LOCK = Lock()
_PROGRESS_STATE = {"blocked_until": 0.0}
_EXECUTION_ATTEMPT: ContextVar[tuple[str, str] | None] = ContextVar("media_execution_attempt", default=None)
_EXECUTION_STAGE: ContextVar[str | None] = ContextVar("media_execution_stage", default=None)
_FAILURE_DETAIL_RE = re.compile(r"(?i)(bearer\s+|api[-_ ]?key\s*[=:]\s*|token\s*[=:]\s*)[^\s,;]+")


def safe_failure_detail(exc: BaseException | str | None, *, limit: int = 240) -> str | None:
    """Return a bounded diagnostic that does not expose credentials or tracebacks."""
    if exc is None:
        return None
    if isinstance(exc, BaseException):
        text = f"{type(exc).__name__}: {exc}"
    else:
        text = str(exc)
    text = _FAILURE_DETAIL_RE.sub(r"\1[redacted]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] if text else None


def reset_progress_circuit() -> None:
    with _PROGRESS_LOCK:
        _PROGRESS_STATE["blocked_until"] = 0.0


def register_execution(
    request_id: str,
    capability: MediaCapabilityId,
    *,
    metadata: dict[str, Any] | None = None,
) -> MediaTaskRecord | None:
    request_id = str(request_id or "").strip()
    if not request_id:
        return None
    try:
        existing = get_record_by_request_id(request_id)
        if existing is not None:
            return existing
        record = new_record(request_id, capability, metadata)
        # Already-running legacy worker telemetry is observational. A shared
        # reservation won't replace another API process's request index.
        try:
            persisted, _ = reserve_task_record(record)
        except Exception:
            cache_task_record(record)
            return record
        return persisted
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution register failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        return None


def new_record(request_id: str, capability: MediaCapabilityId, metadata: dict[str, Any] | None) -> MediaTaskRecord:
    provider_id, backend_id = _PROVIDER_BACKENDS.get(capability, ("worker", "local"))
    now = time.time()
    return MediaTaskRecord(
        task_id=str(ULID()),
        request_id=request_id,
        capability=capability,
        state="queued",
        provider_id=provider_id,
        backend_id=backend_id,
        submitted_at=now,
        payload=dict(metadata or {}),
        updated_at=now,
    )


class MediaSubmissionConflictError(ValueError):
    """A request ID was already associated with other parameters."""


def reserve_execution_submission(record: MediaTaskRecord, *, arguments: dict[str, Any]) -> tuple[MediaTaskRecord, bool]:
    body = json.dumps([record.capability, arguments], ensure_ascii=False, sort_keys=True).encode()
    token = (settings.api_bearer_token or "").strip().encode()
    if not token:
        raise RuntimeError("media task reservation unavailable")
    fingerprint = hmac.new(token, body, hashlib.sha256).hexdigest()
    record.submission_fingerprint = fingerprint
    reserved, created = reserve_task_record(record)
    if reserved.capability != record.capability or not hmac.compare_digest(
        reserved.submission_fingerprint or "", fingerprint
    ):
        raise MediaSubmissionConflictError("request ID already associated with other media parameters")
    return reserved, created


def dispatch_is_confirmed(record: MediaTaskRecord) -> bool:
    return (
        record.dispatch_confirmed_at is not None
        or record.celery_task_id is not None
        or record.started_at is not None
        or record.execution_observed_at is not None
        or record.state in {"running", "succeeded"}
        or any(stage.get("stage") != "queued" or stage.get("status") == "completed" for stage in record.stages)
    )


def attach_celery_task(record: MediaTaskRecord, celery_task_id: str | None) -> MediaTaskRecord | None:
    """Persist the actual broker acknowledgement. Do not report a local-only success."""
    if not celery_task_id:
        return None
    now = time.time()
    return update_shared_task_record(
        record.task_id,
        guard=lambda current: current.request_id == record.request_id
        and current.capability == record.capability
        and current.celery_task_id in {None, str(celery_task_id)},
        celery_task_id=str(celery_task_id),
        dispatch_confirmed_at=now,
        updated_at=now,
    )


async def execution_started(
    request_id: str,
    capability: MediaCapabilityId,
    *,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        record = get_record_by_request_id(request_id) or register_execution(request_id, capability, metadata=metadata)
        if record is None or record.capability != capability or record.state in _TERMINAL_STATES:
            return
        now = time.time()
        attempt_id = uuid4().hex
        _EXECUTION_ATTEMPT.set((request_id, attempt_id))
        update_task_record(
            record.task_id,
            state="running",
            started_at=record.started_at if record.started_at is not None else now,
            execution_observed_at=now,
            execution_attempt_id=attempt_id,
            last_progress_at=now,
            updated_at=now,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution start failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )


def matches_execution_attempt(record: MediaTaskRecord) -> bool:
    attempt = _EXECUTION_ATTEMPT.get()
    return attempt is None or attempt[0] != record.request_id or record.execution_attempt_id in {None, attempt[1]}


def new_stage_event(stage: str, status: str, detail: str | None) -> dict[str, Any] | None:
    rows = normalize_stages([
        {
            "stage": stage,
            "status": status,
            "detail": detail,
            "at": time.time(),
            "event_id": uuid4().hex,
        }
    ])
    return rows[0] if rows else None


def record_stage(
    request_id: str,
    stage: str,
    status: str = "completed",
    detail: str | None = None,
    *,
    event: dict[str, Any] | None = None,
) -> bool:
    try:  # noqa: PLW0717 - stage metadata and its exception use the same boundary
        record = get_record_by_request_id(request_id)
        event = event or new_stage_event(stage, status, detail)
        if event is None:
            return False
        if record is None:
            # Actual worker progress can still be reported to a Bot that has a
            # legal registration, even when the shared ledger is unavailable.
            return True
        if record.state in _TERMINAL_STATES or not matches_execution_attempt(record):
            return False
        changes = {"updated_at": event["at"]}
        if stage != "queued":
            changes.update(
                state="running",
                started_at=record.started_at if record.started_at is not None else event["at"],
                execution_observed_at=event["at"],
            )
        updated = update_task_record(record.task_id, append_stage=event, guard=matches_execution_attempt, **changes)
        return updated is not None and any(row.get("event_id") == event.get("event_id") for row in updated.stages)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution stage failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        return False


async def report_progress(
    request_id: str,
    *,
    stage: str,
    status: str,
    detail: str | None = None,
    event: dict[str, Any] | None = None,
) -> bool:
    token = (settings.api_bearer_token or "").strip()
    request_id = str(request_id or "").strip()
    if not token or not request_id:
        return False
    now = time.monotonic()
    with _PROGRESS_LOCK:
        if now < _PROGRESS_STATE["blocked_until"]:
            return False
    base = f"http://{settings.callback_host}:{int(settings.callback_port)}"
    url = f"{base}{PROGRESS_PATH.format(request_id=request_id)}"
    safe = event or new_stage_event(stage, status, detail)
    if safe is None:
        return False
    payload = {"stage": safe["stage"], "status": safe["status"], "detail": safe["detail"]}
    if event is not None:
        payload.update(event_id=safe["event_id"], occurred_at=safe["at"])
        if safe.get("failure_class"):
            payload["failure_class"] = safe["failure_class"]
        if safe.get("failure_detail"):
            payload["failure_detail"] = safe["failure_detail"]
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=_PROGRESS_TIMEOUT_SEC,
            )
        if response.status_code >= 500:
            raise httpx.HTTPStatusError("progress rejected", request=response.request, response=response)
    except Exception as exc:  # noqa: BLE001
        with _PROGRESS_LOCK:
            _PROGRESS_STATE["blocked_until"] = time.monotonic() + _PROGRESS_CIRCUIT_SEC
        logger.debug(
            "media progress report failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        return False
    if response.status_code >= 400:
        logger.debug(
            "media progress rejected{} status={}",
            log_id_suffix(request_id, label="request_id"),
            response.status_code,
        )
        return False
    return True


async def execution_stage(
    request_id: str,
    stage: str,
    status: str = "completed",
    detail: str | None = None,
    failure_class: str | None = None,
) -> None:
    event = new_stage_event(stage, status, detail)
    if event is None:
        return
    if status == "started":
        _EXECUTION_STAGE.set(stage)
    elif status == "failed" or status == "completed":
        _EXECUTION_STAGE.set(None)
    if status == "failed":
        event["failure_class"] = failure_class or STAGE_FAILURE_CLASSES.get(stage) or "task_failed"
        event["failure_detail"] = safe_failure_detail(detail)
    if await asyncio.to_thread(record_stage, request_id, stage, status, detail, event=event):
        await report_progress(request_id, stage=stage, status=status, detail=detail, event=event)


async def execution_failed(request_id: str, exc: BaseException, *, failure_class: str | None = None) -> None:
    """Persist an unexpected worker exception and notify the Bot with its cause."""
    stage = _EXECUTION_STAGE.get() or "worker"
    detail = safe_failure_detail(exc)
    event = new_stage_event(stage, "failed", None)
    if event is not None:
        event.update(
            failure_class=failure_class or STAGE_FAILURE_CLASSES.get(stage) or "task_failed",
            failure_detail=detail,
        )
        await asyncio.to_thread(record_stage, request_id, stage, "failed", None, event=event)
        await report_progress(request_id, stage=stage, status="failed", event=event)
    execution_finished(request_id, succeeded=False)


async def emit_execution_progress(
    request_id: str,
    stage: str = "queued",
    status: str = "completed",
    detail: str | None = None,
) -> None:
    # The broker accepted this submission. Unlike a worker stage it does not
    # imply that execution started. Never regress a worker already running.
    try:
        record = get_record_by_request_id(request_id)
        if record is not None and stage == "queued":
            if record.state in _TERMINAL_STATES or any(row.get("stage") == "queued" for row in record.stages):
                return
            at = record.dispatch_confirmed_at or time.time()
            if record.started_at is not None:
                at = min(at, record.started_at)
            update_shared_task_record(
                record.task_id,
                append_stage={"stage": stage, "status": status, "at": at, "detail": None},
                updated_at=at,
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media queue observation failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
    await report_progress(request_id, stage=stage, status=status, detail=detail)


def execution_finished(request_id: str, *, succeeded: bool, result_metadata: dict[str, Any] | None = None) -> None:
    try:
        record = get_record_by_request_id(request_id)
        if record is None or record.state in _TERMINAL_STATES:
            return
        now = time.time()
        update_task_record(
            record.task_id,
            guard=matches_execution_attempt,
            state="succeeded" if succeeded else "failed",
            failure_class=None
            if succeeded
            else (record.stages[-1].get("failure_class") if record.stages else None) or "task_failed",
            finished_at=now,
            updated_at=now,
            data=public_metadata(result_metadata) if result_metadata else None,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution finish failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )


def elapsed_media_ms(start: float | None, end: float | None) -> int | None:
    if start is None or end is None or not math.isfinite(start) or not math.isfinite(end):
        return None
    duration = (end - start) * 1000
    return int(duration) if 0 <= duration <= 604_800_000 else None


def callback_execution_summary(request_id: str, *, succeeded: bool) -> dict[str, str]:
    """Return only execution facts; omit payload and raw errors."""
    try:
        record, source = task_snapshot_by_id(request_id)
    except Exception:
        return {}
    # A process-local worker observation could be missing the real reservation
    # and its shared ID; an actual callback still goes through without summary.
    if source != "redis" or record is None or record.request_id != request_id:
        return {}
    if record.state == "timeout":
        # A legal late worker callback may still be processed by Bot. Do not
        # reinterpret the observation timeout as the worker's actual result.
        return {"remote_task_id": record.task_id}
    if record.state != ("succeeded" if succeeded else "failed"):
        return {}
    summary = {"remote_task_id": record.task_id}
    for key, value in (
        ("queue_wait_ms", elapsed_media_ms(record.submitted_at, record.started_at)),
        (
            "task_runtime_ms",
            None if record.result_observed else elapsed_media_ms(record.started_at, record.finished_at),
        ),
    ):
        if value is not None:
            summary[key] = str(value)
    allowed_failures = {
        "timeout",
        "connect_error",
        "provider_unavailable",
        "unsupported_operation",
        "invalid_upstream_response",
        "runtime_overloaded",
        "rate_limited",
        "task_failed",
        "internal_error",
        "download_failed",
        "separation_failed",
        "synthesis_failed",
        "worker_lost",
        *STAGE_FAILURE_CLASSES.values(),
    }
    if not succeeded and record.failure_class in allowed_failures:
        summary["failure_class"] = record.failure_class
    if not succeeded and record.stages:
        detail = record.stages[-1].get("failure_detail")
        if isinstance(detail, str) and detail:
            summary["failure_detail"] = detail
    return summary


def record_callback_outcome(request_id: str, *, state: str, result_code: str | None = None) -> None:
    """A Bot acknowledgement is distinct from successful media execution or QQ delivery."""
    try:
        record = get_record_by_request_id(request_id)
        if record is None:
            return
        update_task_record(
            record.task_id,
            callback_state=state,
            callback_result_code=result_code
            if isinstance(result_code, str) and result_code in {"ok", "failed", "ignored"}
            else None,
            callback_finished_at=time.time(),
            bot_callback_notified=state == "acknowledged",
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media callback observation failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
