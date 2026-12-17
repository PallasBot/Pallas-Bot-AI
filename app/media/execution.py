"""媒体任务执行跟踪：统一记录直接端点任务，并向 Bot 推送阶段进度。"""

from __future__ import annotations

import time
from threading import Lock
from typing import Any

import httpx
from ulid import ULID

from app.core.config import settings
from app.core.logger import log_id_suffix, logger
from app.media.store import (
    MediaCapabilityId,
    MediaTaskRecord,
    get_record_by_request_id,
    store_task_record,
    update_task_record,
)

PROGRESS_PATH = "/pallas/api/internal/media-tasks/{request_id}/progress"
_PROGRESS_TIMEOUT_SEC = 2.0
_PROGRESS_CIRCUIT_SEC = 30.0
_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
_PROVIDER_BACKENDS: dict[str, tuple[str, str]] = {
    "media.sing": ("sing-worker", "sing-local"),
    "media.tts": ("tts-worker", "tts-local"),
    "media.play": ("fast-worker", "play-local"),
    "media.request": ("fast-worker", "request-local"),
    "media.draw": ("draw-worker", "draw-local"),
}
_PROGRESS_LOCK = Lock()
_PROGRESS_STATE = {"blocked_until": 0.0}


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
        provider_id, backend_id = _PROVIDER_BACKENDS.get(capability, ("worker", "local"))
        now = time.time()
        record = MediaTaskRecord(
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
        store_task_record(record)
        return record
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution register failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        return None


def attach_celery_task(request_id: str, celery_task_id: str | None) -> None:
    if not celery_task_id:
        return
    try:
        record = get_record_by_request_id(request_id)
        if record is None:
            return
        update_task_record(
            record.task_id,
            celery_task_id=str(celery_task_id),
            updated_at=time.time(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution attach failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )


async def execution_started(
    request_id: str,
    capability: MediaCapabilityId,
    *,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        record = get_record_by_request_id(request_id) or register_execution(request_id, capability, metadata=metadata)
        if record is None or record.state in _TERMINAL_STATES:
            return
        now = time.time()
        update_task_record(
            record.task_id,
            state="running",
            started_at=record.started_at or now,
            updated_at=now,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution start failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )


def record_stage(request_id: str, stage: str, status: str = "completed", detail: str | None = None) -> None:
    try:
        record = get_record_by_request_id(request_id)
        if record is None or record.state in _TERMINAL_STATES:
            return
        now = time.time()
        stages = list(record.stages or [])
        clean_detail = str(detail)[:200] if detail is not None else None
        stages.append({
            "stage": str(stage)[:64],
            "status": str(status or "completed")[:32],
            "at": now,
            "detail": clean_detail,
        })
        changes: dict[str, Any] = {
            "stages": stages,
            "updated_at": now,
            "state": "running",
            "started_at": record.started_at or now,
        }
        update_task_record(record.task_id, **changes)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution stage failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )


async def report_progress(
    request_id: str,
    *,
    stage: str,
    status: str,
    detail: str | None = None,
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
    payload = {"stage": stage, "status": status, "detail": detail}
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
        if response.status_code >= 400:
            logger.debug(
                "media progress rejected{} status={}",
                log_id_suffix(request_id, label="request_id"),
                response.status_code,
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        with _PROGRESS_LOCK:
            _PROGRESS_STATE["blocked_until"] = time.monotonic() + _PROGRESS_CIRCUIT_SEC
        logger.debug(
            "media progress report failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        return False


async def execution_stage(
    request_id: str,
    stage: str,
    status: str = "completed",
    detail: str | None = None,
) -> None:
    record_stage(request_id, stage, status, detail)
    await report_progress(request_id, stage=stage, status=status, detail=detail)


async def emit_execution_progress(
    request_id: str,
    stage: str = "queued",
    status: str = "completed",
    detail: str | None = None,
) -> None:
    await report_progress(request_id, stage=stage, status=status, detail=detail)


def execution_finished(request_id: str, *, succeeded: bool) -> None:
    try:
        record = get_record_by_request_id(request_id)
        if record is None or record.state in _TERMINAL_STATES:
            return
        now = time.time()
        changes: dict[str, Any] = {
            "state": "succeeded" if succeeded else "failed",
            "finished_at": now,
            "updated_at": now,
        }
        if not succeeded:
            changes["failure_class"] = "task_failed"
        update_task_record(record.task_id, **changes)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "media execution finish failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
