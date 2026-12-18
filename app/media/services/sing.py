import asyncio

from fastapi import HTTPException

from app.core.celery import require_celery_task_package, resolve_celery_queue_for_task
from app.core.config import settings
from app.core.logger import log_id_clause, logger, short_log_id
from app.media.execution import (
    MediaSubmissionConflictError,
    attach_celery_task,
    dispatch_is_confirmed,
    emit_execution_progress,
    new_record,
    reserve_execution_submission,
)
from app.media.models import resolve_sing_speaker


def ensure_sing_worker() -> None:
    try:
        require_celery_task_package("sing")
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


async def reserve_direct(request_id, capability, metadata, *, arguments=None):
    try:
        record, created = await asyncio.to_thread(
            reserve_execution_submission,
            new_record(request_id, capability, metadata),
            arguments=metadata if arguments is None else arguments,
        )
        if not created and record.state in {"failed", "cancelled", "timeout"}:
            raise direct_submission_error("task_terminal", "existing media task is terminal")
        if not created and not dispatch_is_confirmed(record):
            raise direct_submission_error("dispatch_unknown", "media task dispatch unconfirmed")
        return record, created
    except HTTPException:
        raise
    except MediaSubmissionConflictError as exc:
        raise HTTPException(status_code=409, detail="media request ID conflict") from exc
    except Exception as exc:
        raise direct_submission_error("reservation_unavailable", "media task reservation unavailable") from exc


def direct_submission_error(code: str, message: str) -> HTTPException:
    # Neither an HTTP 503 nor an ambiguous result clears Bot's existing binding.
    return HTTPException(status_code=503, detail={"code": code, "message": message})


async def confirm_direct_dispatch(record, celery_task_id):
    confirmed = await asyncio.to_thread(attach_celery_task, record, celery_task_id)
    if confirmed is None:
        raise direct_submission_error("dispatch_unknown", "media task dispatch unconfirmed")
    if confirmed.state in {"failed", "cancelled", "timeout"}:
        raise direct_submission_error("task_terminal", "existing media task is terminal")


async def sing(
    request_id: str,
    speaker: str,
    song_id: int,
    key: int,
    chunk_index: int,
    sing_length: int | None = None,
):
    from app.workers.sing import sing_task

    ensure_sing_worker()
    resolved = resolve_sing_speaker(speaker)
    length = sing_length if sing_length is not None and sing_length > 0 else settings.sing_length
    record, created = await reserve_direct(
        request_id,
        "media.sing",
        {
            "speaker": resolved,
            "song_id": song_id,
            "key": key,
            "chunk_index": chunk_index,
            "sing_length": length,
        },
    )
    if not created:
        return record.celery_task_id or record.task_id
    try:
        task = sing_task.apply_async(
            args=(request_id, resolved, song_id, length, chunk_index, key),
            queue=resolve_celery_queue_for_task("sing"),
            retry=False,
            argsrepr="(<redacted>)",
        )
    except Exception as exc:
        # The broker could already have accepted the message before disconnect.
        raise direct_submission_error("dispatch_unknown", "media task dispatch unconfirmed") from exc
    await confirm_direct_dispatch(record, getattr(task, "id", None))
    await emit_execution_progress(request_id, "queued", "completed")
    logger.info(
        "sing task submitted{} speaker={} song_id={} task={}",
        log_id_clause(request_id, label="request_id"),
        resolved,
        song_id,
        short_log_id(task.id),
    )
    return task.id


async def play(request_id: str, speaker: str = ""):
    from app.workers.fast import play_task

    ensure_sing_worker()
    resolved = resolve_sing_speaker(speaker) if (speaker or "").strip() else (speaker or "")
    record, created = await reserve_direct(request_id, "media.play", {"speaker": resolved or None})
    if not created:
        return request_id
    try:
        task = play_task.apply_async(
            args=(request_id, resolved),
            queue=resolve_celery_queue_for_task("play"),
            retry=False,
            argsrepr="(<redacted>)",
        )
    except Exception as exc:
        # The broker could already have accepted the message before disconnect.
        raise direct_submission_error("dispatch_unknown", "media task dispatch unconfirmed") from exc
    await confirm_direct_dispatch(record, getattr(task, "id", None))
    await emit_execution_progress(request_id, "queued", "completed")
    logger.info(
        "play task submitted{} speaker={} task={}",
        log_id_clause(request_id, label="request_id"),
        resolved or "default",
        short_log_id(task.id),
    )
    return request_id


async def download(request_id: str, song_id: int):
    from app.workers.fast import request_task

    ensure_sing_worker()
    record, created = await reserve_direct(request_id, "media.request", {"song_id": song_id})
    if not created:
        return record.celery_task_id or record.task_id
    try:
        task = request_task.apply_async(
            args=(request_id, song_id),
            queue=resolve_celery_queue_for_task("request"),
            retry=False,
            argsrepr="(<redacted>)",
        )
    except Exception as exc:
        # The broker could already have accepted the message before disconnect.
        raise direct_submission_error("dispatch_unknown", "media task dispatch unconfirmed") from exc
    await confirm_direct_dispatch(record, getattr(task, "id", None))
    await emit_execution_progress(request_id, "queued", "completed")
    logger.info(
        "download task submitted{} song_id={} task={}",
        log_id_clause(request_id, label="request_id"),
        song_id,
        short_log_id(task.id),
    )
    return task.id
