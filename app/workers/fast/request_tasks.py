from __future__ import annotations

import asyncio

import anyio

from app.core.celery import celery_app
from app.core.logger import log_id_suffix, logger, task_log
from app.media.execution import execution_failed, execution_stage, execution_started
from app.media.services.callback import callback


def run_celery_async(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()


@celery_app.task(name="request")
def request_task(request_id: str, song_id: int):
    return run_celery_async(_request_task_with_failure_report(request_id, song_id))


async def _request_task_with_failure_report(request_id: str, song_id: int):
    try:
        return await _request_task_async(request_id, song_id)
    except Exception as exc:
        await execution_failed(request_id, exc)
        await callback(request_id, status="failed")
        raise


async def _request_task_async(request_id: str, song_id: int):
    from app.media.services.ncm_loader import download  # noqa: PLC0415 — fast worker 需保持轻量导入

    # 从网易云下载
    task_log("request task started{} song_id={}", log_id_suffix(request_id), song_id)
    await execution_started(request_id, "media.request")
    await execution_stage(request_id, "download", "started")
    origin = await download(song_id)
    if not origin:
        logger.error("request task download failed{} song_id={}", log_id_suffix(request_id), song_id)
        await execution_stage(request_id, "download", "failed", "source_not_found")
        await callback(request_id, status="failed")
        return False
    await execution_stage(request_id, "download", "completed")

    # 直接回调回去

    async with await anyio.open_file(origin, "rb") as f:
        file = await f.read()
        task_log(
            "request task sending callback{} song_id={} bytes={}",
            log_id_suffix(request_id),
            song_id,
            len(file),
        )
        await callback(
            request_id,
            audio=file,
            song_id=str(song_id),
            chunk_index=0,
            key=0,
        )

    task_log("request task completed{} song_id={}", log_id_suffix(request_id), song_id)
    return True
