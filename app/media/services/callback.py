import asyncio

import httpx

from app.core.config import settings
from app.core.logger import log_id_suffix, logger, task_log
from app.media.execution import callback_execution_summary, execution_finished, record_callback_outcome
from app.utils.retry import async_retry

CALLBACK_URL = f"http://{settings.callback_host}:{settings.callback_port}/callback"


def should_retry_callback(exc: BaseException) -> bool:
    if not (settings.api_bearer_token or "").strip():
        return False
    # ReadTimeout：请求体多半已送达，Bot 可能仍在发语音；再重试会重复投递。
    if isinstance(exc, httpx.ReadTimeout):
        logger.warning("callback ReadTimeout, skip retry to avoid duplicate delivery")
        return False
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def resolve_callback_timeout(*, use_file_timeout: bool) -> int:
    """显式选择回调超时：带文件投递用 callback_file_timeout，否则用 callback_timeout。"""
    if use_file_timeout:
        return settings.callback_file_timeout
    return settings.callback_timeout


@async_retry(
    max_attempts=settings.callback_max_retries,
    delay=3,
    retry_filter=should_retry_callback,
)
async def send_callback(
    url: str,
    data: dict,
    files: dict = None,
    *,
    use_file_timeout: bool = False,
):
    timeout = resolve_callback_timeout(use_file_timeout=use_file_timeout)
    token = (settings.api_bearer_token or "").strip()
    if not token:
        raise RuntimeError("AI callback Bearer token is not configured")
    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.post(
            url,
            data=data,
            files=files,
            timeout=timeout,
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        return resp.json()


async def callback(
    request_id: str,
    status: str = "success",
    text: str = None,
    audio: bytes = None,
    song_id: str = None,
    chunk_index: int = None,
    key: int = None,
    history_summary: str | None = None,
    history_keep_messages: int | None = None,
    agent_trace: str | None = None,
):
    callback_url = f"{CALLBACK_URL}/{request_id}"
    if status in {"success", "failed"}:
        await asyncio.to_thread(
            execution_finished,
            request_id,
            succeeded=status == "success",
            result_metadata={
                "file_size": len(audio) if audio is not None else None,
                "song_id": song_id,
                "chunk_index": chunk_index,
                "key": key,
            },
        )

    data = {"status": status}
    if status in {"success", "failed"}:
        data.update(await asyncio.to_thread(callback_execution_summary, request_id, succeeded=status == "success"))
    task_log(
        (
            "preparing bot callback{} status={} has_text={} has_audio={} song_id={} chunk_index={} "
            "key={} history_summary={} history_keep_messages={} agent_trace={}"
        ),
        log_id_suffix(request_id, label="request_id"),
        status,
        bool(text),
        audio is not None,
        song_id,
        chunk_index,
        key,
        bool(history_summary),
        history_keep_messages,
        bool(agent_trace),
    )

    if status == "failed":
        try:
            result = await send_callback(callback_url, data, use_file_timeout=False)
            record_callback_outcome(
                request_id,
                state="acknowledged",
                result_code=result.get("message") if isinstance(result, dict) else None,
            )
            task_log(
                "bot callback completed{} status=failed",
                log_id_suffix(request_id, label="request_id"),
            )
        except httpx.HTTPStatusError as err:
            record_callback_outcome(
                request_id, state="rejected" if 400 <= err.response.status_code < 500 else "unknown"
            )
            logger.warning(
                "bot callback failed{} http={}",
                log_id_suffix(request_id, label="request_id"),
                err.response.status_code,
            )
        except Exception as exc:
            record_callback_outcome(request_id, state="unknown")
            logger.error(
                "bot callback error{} status=failed error_type={}",
                log_id_suffix(request_id, label="request_id"),
                type(exc).__name__,
            )
        return

    if text:
        data["text"] = text
    if song_id:
        data["song_id"] = song_id
    if chunk_index is not None:
        data["chunk_index"] = chunk_index
    if key is not None:
        data["key"] = key
    if history_summary:
        data["history_summary"] = history_summary
    if history_keep_messages is not None:
        data["history_keep_messages"] = str(int(history_keep_messages))
    if agent_trace:
        data["agent_trace"] = agent_trace

    try:
        if audio:
            result = await send_callback(
                callback_url,
                data,
                files={"file": audio},
                use_file_timeout=True,
            )
        else:
            result = await send_callback(callback_url, data, use_file_timeout=False)
    except httpx.HTTPStatusError as err:
        record_callback_outcome(request_id, state="rejected" if 400 <= err.response.status_code < 500 else "unknown")
        logger.warning(
            "bot callback failed{} http={}",
            log_id_suffix(request_id, label="request_id"),
            err.response.status_code,
        )
    except Exception as exc:
        record_callback_outcome(request_id, state="unknown")
        logger.error(
            "bot callback error{} status={} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            status,
            type(exc).__name__,
        )
    else:
        record_callback_outcome(
            request_id,
            state="acknowledged",
            result_code=result.get("message") if isinstance(result, dict) else None,
        )
        task_log(
            "bot callback completed{} status={}",
            log_id_suffix(request_id, label="request_id"),
            status,
        )
