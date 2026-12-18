from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.core.logger import log_id_suffix, logger
from app.media.execution import callback_execution_summary, record_callback_outcome
from app.media.services.callback import CALLBACK_URL, send_callback

if TYPE_CHECKING:
    from app.media.store import MediaTaskRecord


async def notify_sing_media_task_failed(record: MediaTaskRecord) -> None:
    if record.capability != "media.sing":
        return
    if record.bot_callback_notified:
        return
    request_id = (record.request_id or "").strip()
    if not request_id:
        return
    callback_url = f"{CALLBACK_URL}/{request_id}"
    try:
        summary = await asyncio.to_thread(callback_execution_summary, request_id, succeeded=False)
        result = await send_callback(callback_url, {"status": "failed", **summary})
    except Exception as exc:
        record_callback_outcome(request_id, state="unknown")
        logger.warning(
            "sing media task callback failed{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        return
    record_callback_outcome(
        request_id,
        state="acknowledged",
        result_code=result.get("message") if isinstance(result, dict) else None,
    )
