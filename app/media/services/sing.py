import asyncio

from fastapi import HTTPException

from app.core.celery import require_celery_task_package, resolve_celery_queue_for_task
from app.core.config import settings
from app.core.logger import log_id_clause, logger, short_log_id
from app.media.execution import (
    MediaSubmissionConflictError,
    attach_celery_task,
    emit_execution_progress,
    execution_finished,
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
        if not created and record.celery_task_id is None and record.state not in {"running", "succeeded"}:
            raise HTTPException(status_code=503, detail="media task dispatch unconfirmed")
        return record, created
    except HTTPException:
        raise
    except MediaSubmissionConflictError as exc:
        raise HTTPException(status_code=409, detail="media request ID conflict") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="media task reservation unavailable") from exc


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
        )
    except Exception:
        execution_finished(request_id, succeeded=False)
        raise
    attach_celery_task(request_id, task.id)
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
    _, created = await reserve_direct(request_id, "media.play", {"speaker": resolved or None})
    if not created:
        return request_id
    try:
        task = play_task.apply_async(
            args=(request_id, resolved),
            queue=resolve_celery_queue_for_task("play"),
        )
    except Exception:
        execution_finished(request_id, succeeded=False)
        raise
    attach_celery_task(request_id, task.id)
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
        )
    except Exception:
        execution_finished(request_id, succeeded=False)
        raise
    attach_celery_task(request_id, task.id)
    await emit_execution_progress(request_id, "queued", "completed")
    logger.info(
        "download task submitted{} song_id={} task={}",
        log_id_clause(request_id, label="request_id"),
        song_id,
        short_log_id(task.id),
    )
    return task.id
