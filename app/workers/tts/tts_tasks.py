import asyncio

from app.core.celery import celery_app
from app.core.logger import log_id_clause, logger
from app.media.assets import asset_use
from app.media.execution import execution_stage, execution_started
from app.media.models import resolve_tts_request
from app.media.services.callback import callback
from app.media.services.translator import translate_for_tts
from app.utils.gpu_locker import get_gpu_locker
from app.workers.tts.GPT_SoVITS.interface import tts_handle

gpu_locker = get_gpu_locker()


def tts_req(text: str, media_type: str = "wav"):
    logger.debug("tts input chars={}", len(text))
    text_lang_override = None
    translated_text = translate_for_tts(text)
    if translated_text:
        text = translated_text
        text_lang_override = "ja"
        logger.debug("tts translated chars={}", len(text))
    elif translated_text is None:
        logger.debug("tts translation disabled or failed, use original text")

    req = resolve_tts_request(text=text, media_type=media_type)
    if text_lang_override:
        req["text_lang"] = text_lang_override

    try:
        audio_data = tts_handle(req)
    except Exception as e:
        logger.error("tts processing failed: {}", type(e).__name__)
        return None
    return audio_data


@celery_app.task(name="tts")
def tts_task(request_id: str, text: str, media_type: str = "wav"):
    with asset_use(["tts"]):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_tts_task_async(request_id, text, media_type))
        finally:
            loop.close()


async def _tts_task_async(request_id: str, text: str, media_type: str = "wav"):
    logger.info("tts task started{} media_type={}", log_id_clause(request_id, label="request_id"), media_type)
    await execution_started(request_id, "media.tts")
    await execution_stage(request_id, "synthesize", "started")
    try:
        with gpu_locker.acquire(
            unload_llm=True,
            owner={"kind": "tts", "request_id": request_id, "media_type": media_type},
        ):
            req = resolve_tts_request(text=text, media_type=media_type)
            translated_text = translate_for_tts(text)
            if translated_text:
                req["text"] = translated_text
                req["text_lang"] = "ja"
            # 未开启或翻译失败：保留原文与配置 text_lang（通常为 zh）
            audio_data = tts_handle(req)
    except Exception as exc:
        logger.error(
            "tts task init or run failed{} error_type={}",
            log_id_clause(request_id, label="request_id"),
            type(exc).__name__,
        )
        await execution_stage(request_id, "synthesize", "failed", f"{type(exc).__name__}: {exc}")
        await callback(request_id, status="failed")
        return
    if audio_data:
        await execution_stage(request_id, "synthesize", "completed")
        logger.info("tts task completed{} bytes={}", log_id_clause(request_id, label="request_id"), len(audio_data))
        await callback(request_id, audio=audio_data)
    else:
        await execution_stage(request_id, "synthesize", "failed", "tts_returned_no_output")
        logger.warning("tts task produced no output{}", log_id_clause(request_id, label="request_id"))
        await callback(request_id, status="failed")
