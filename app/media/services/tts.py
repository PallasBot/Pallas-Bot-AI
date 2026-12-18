from app.core.logger import log_id_clause, logger, short_log_id
from app.media.execution import emit_execution_progress
from app.media.services.sing import confirm_direct_dispatch, direct_submission_error, reserve_direct
from app.workers.tts import tts_task


async def tts(request_id: str, text: str):
    record, created = await reserve_direct(request_id, "media.tts", {"text_chars": len(text)}, arguments={"text": text})
    if not created:
        return record.celery_task_id or record.task_id
    try:
        task = tts_task.apply_async(args=(request_id, text), retry=False, argsrepr="(<redacted>)")
    except Exception as exc:
        raise direct_submission_error("dispatch_unknown", "media task dispatch unconfirmed") from exc
    await confirm_direct_dispatch(record, getattr(task, "id", None))
    await emit_execution_progress(request_id, "queued", "completed")
    logger.info(
        "tts task submitted{} task={}",
        log_id_clause(request_id, label="request_id"),
        short_log_id(task.id),
    )
    return task.id
