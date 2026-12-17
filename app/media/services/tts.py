from app.core.logger import log_id_clause, logger, short_log_id
from app.media.execution import (
    attach_celery_task,
    emit_execution_progress,
    execution_finished,
    register_execution,
)
from app.workers.tts import tts_task


async def tts(request_id: str, text: str):
    register_execution(request_id, "media.tts", metadata={"text_chars": len(text)})
    try:
        task = tts_task.delay(request_id, text)
    except Exception:
        execution_finished(request_id, succeeded=False)
        raise
    attach_celery_task(request_id, task.id)
    await emit_execution_progress(request_id, "queued", "completed")
    logger.info(
        "tts task submitted{} task={}",
        log_id_clause(request_id, label="request_id"),
        short_log_id(task.id),
    )
    return task.id
