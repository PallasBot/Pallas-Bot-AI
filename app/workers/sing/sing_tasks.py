import asyncio
import os
import stat
import sys
from contextlib import suppress
from pathlib import Path

import anyio
from asyncer import asyncify

from app.core.celery import celery_app
from app.core.config import settings
from app.core.logger import log_id_suffix, logger, task_log
from app.media.assets import asset_use
from app.media.execution import execution_failed, execution_stage, execution_started
from app.media.services.callback import callback
from app.media.services.ncm_loader import download
from app.media.sing.inference import inference
from app.utils.gpu_locker import get_gpu_locker

from .cache_paths import archive_legacy_cache, legacy_stage_path, speaker_cache_dir, stage_cache_path
from .mixer import mix, splice
from .separater import separate
from .slicer import slice_audio

gpu_locker = get_gpu_locker(settings.sing_cuda_device)
SING_ROOT = Path("resource/sing")


@celery_app.task(name="sing.cache_archive", ignore_result=True)
def archive_legacy_cache_task(stage: str, speaker: str, source: str) -> None:
    archived = archive_legacy_cache(stage, speaker, Path(source), root=SING_ROOT)
    if archived is None:
        logger.debug("sing legacy cache archive skipped: stage={} speaker={}", stage, speaker)


def touch_cache_path(path: Path) -> None:
    with suppress(OSError):
        os.utime(path, None)


def _is_nonempty_file(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def find_stage_cache(stage: str, speaker: str, filename: str) -> Path | None:
    current = stage_cache_path(stage, speaker, filename, root=SING_ROOT)
    if _is_nonempty_file(current):
        touch_cache_path(current)
        return current

    legacy = legacy_stage_path(stage, filename, root=SING_ROOT)
    if _is_nonempty_file(legacy):
        touch_cache_path(legacy)
        archive_legacy_cache_task.delay(stage, speaker, str(legacy))
        return legacy
    return None


def find_stage_matches(stage: str, speaker: str, pattern: str) -> list[Path]:
    current = [
        p for p in sorted(speaker_cache_dir(stage, speaker, root=SING_ROOT).glob(pattern)) if _is_nonempty_file(p)
    ]
    if current:
        return current

    legacy = [p for p in sorted((SING_ROOT / stage).glob(pattern)) if _is_nonempty_file(p)]
    for path in legacy:
        archive_legacy_cache_task.delay(stage, speaker, str(path))
    return legacy


async def _download_song_source(song_id: int) -> tuple[Path | None, str | None]:
    loader = sys.modules.get("app.media.services.ncm_loader")
    download_with_reason = getattr(loader, "download_with_reason", None) if loader is not None else None
    if (
        callable(download_with_reason)
        and download is getattr(loader, "download", None)
        and getattr(download, "__module__", "") == "app.media.services.ncm_loader"
    ):
        return await download_with_reason(song_id)
    return await download(song_id), None


async def sing_audio_callback(
    request_id: str,
    audio: bytes,
    song_id: int,
    chunk_index: int,
    key: int,
) -> None:
    await callback(
        request_id,
        audio=audio,
        song_id=str(song_id),
        chunk_index=chunk_index,
        key=key,
    )


def spliced_chunk_index(path: Path) -> int | None:
    for part in path.stem.split("_"):
        if part.startswith("spliced"):
            try:
                return int(part.replace("spliced", ""))
            except ValueError:
                return None
    return None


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


@celery_app.task(name="sing")
def sing_task(request_id: str, speaker: str, song_id: int, sing_length: int, chunk_index: int, key: int):
    with asset_use(["sing_pallas", "sing_pretrain"]):
        return run_celery_async(
            _sing_task_with_failure_report(request_id, speaker, song_id, sing_length, chunk_index, key)
        )


async def _sing_task_with_failure_report(
    request_id: str, speaker: str, song_id: int, sing_length: int, chunk_index: int, key: int
):
    try:
        return await _sing_task_async(request_id, speaker, song_id, sing_length, chunk_index, key)
    except Exception as exc:
        await execution_failed(request_id, exc)
        await callback(request_id, status="failed")
        raise


async def _sing_task_async(request_id: str, speaker: str, song_id: int, sing_length: int, chunk_index: int, key: int):
    # 下载 -> 切片 -> 人声分离 -> 音色转换（SVC） -> 混音
    # 其中 人声分离和音色转换是吃 GPU 的，所以要加锁，不然显存不够用
    task_log(
        "sing task started{} speaker={} song_id={} sing_length={} chunk_index={} key={}",
        log_id_suffix(request_id),
        speaker,
        song_id,
        sing_length,
        chunk_index,
        key,
    )
    await execution_started(request_id, "media.sing")

    if chunk_index == 0:
        for cache_path in find_stage_matches("splices", speaker, f"{song_id}_*_{key}key_{speaker}.mp3"):
            if cache_path.name.startswith(f"{song_id}_full_"):
                task_log(
                    "sing task hit full cache{} song_id={} key={} speaker={}",
                    log_id_suffix(request_id),
                    song_id,
                    key,
                    speaker,
                )
                await execution_stage(request_id, "cache_hit", "completed", "full")
                touch_cache_path(cache_path)
                async with await anyio.open_file(cache_path, "rb") as f:
                    file = await f.read()
                    task_log(
                        "sing task sending cached full callback{} bytes={}",
                        log_id_suffix(request_id),
                        len(file),
                    )
                    await sing_audio_callback(request_id, file, song_id, 0, key)
                return True
            elif cache_path.name.startswith(f"{song_id}_spliced"):
                task_log(
                    "sing task hit spliced cache{} song_id={} key={} speaker={}",
                    log_id_suffix(request_id),
                    song_id,
                    key,
                    speaker,
                )
                await execution_stage(request_id, "cache_hit", "completed", "chunk")
                touch_cache_path(cache_path)
                async with await anyio.open_file(cache_path, "rb") as f:
                    file = await f.read()
                cached_chunk = spliced_chunk_index(cache_path)
                task_log(
                    "sing task sending cached chunk callback{} bytes={} cached_chunk={}",
                    log_id_suffix(request_id),
                    len(file),
                    cached_chunk,
                )
                if cached_chunk is None:
                    await sing_audio_callback(request_id, file, song_id, chunk_index, key)
                else:
                    await sing_audio_callback(request_id, file, song_id, cached_chunk, key)
                return True
    else:
        cache_path = find_stage_cache("mix", speaker, f"{song_id}_chunk{chunk_index}_{key}key_{speaker}.mp3")
        if cache_path is not None:
            task_log(
                "sing task hit mix cache{} song_id={} chunk_index={} key={} speaker={}",
                log_id_suffix(request_id),
                song_id,
                chunk_index,
                key,
                speaker,
            )
            await execution_stage(request_id, "cache_hit", "completed", "mix")
            await asyncify(splice)(
                cache_path,
                speaker_cache_dir("splices", speaker, root=SING_ROOT),
                False,
                song_id,
                chunk_index,
                speaker,
                key=key,
            )
            async with await anyio.open_file(cache_path, "rb") as f:
                file = await f.read()
            task_log(
                "sing task sending cached mix callback{} bytes={}",
                log_id_suffix(request_id),
                len(file),
            )
            await sing_audio_callback(request_id, file, song_id, chunk_index, key)
            return True

    # 从网易云下载
    task_log("sing task downloading source{} song_id={}", log_id_suffix(request_id), song_id)
    await execution_stage(request_id, "download", "started")
    origin, download_reason = await _download_song_source(song_id)
    if not origin:
        logger.error(
            "sing task download failed{} song_id={} reason={}",
            log_id_suffix(request_id),
            song_id,
            download_reason or "source_not_found",
        )
        detail = f"source_not_found: {download_reason}" if download_reason else "source_not_found"
        await execution_stage(request_id, "download", "failed", detail)
        await callback(request_id, status="failed")
        return False
    await execution_stage(request_id, "download", "completed")
    task_log("sing task download completed{} song_id={}", log_id_suffix(request_id), song_id)

    # 音频切片
    task_log("sing task slicing audio{} size_ms={}", log_id_suffix(request_id), sing_length * 1000)
    await execution_stage(request_id, "slice", "started")
    slices_list = await asyncify(slice_audio)(origin, SING_ROOT / "slices", song_id, size_ms=sing_length * 1000)
    if not slices_list or chunk_index >= len(slices_list):
        if chunk_index == len(slices_list):
            await asyncify(splice)(
                Path("NotExists"),
                speaker_cache_dir("splices", speaker, root=SING_ROOT),
                True,
                song_id,
                chunk_index,
                speaker,
                key=key,
            )
        logger.error(
            "sing task slice failed{} song_id={} chunk_index={} slices_count={}",
            log_id_suffix(request_id),
            song_id,
            chunk_index,
            0 if not slices_list else len(slices_list),
        )
        slice_reason = "no_slices" if not slices_list else "chunk_out_of_range"
        await execution_stage(request_id, "slice", "failed", slice_reason)
        await callback(request_id, status="failed")
        return False
    await execution_stage(request_id, "slice", "completed")

    chunk = slices_list[chunk_index]
    task_log(
        "sing task selected chunk{} song_id={} chunk_index={} total_chunks={}",
        log_id_suffix(request_id),
        song_id,
        chunk_index,
        len(slices_list),
    )

    # 人声分离
    task_log("sing task separating vocals{} key={}", log_id_suffix(request_id), key)
    await execution_stage(request_id, "separate", "started")
    separated = await asyncify(separate)(chunk, SING_ROOT, locker=gpu_locker, key=key)
    if not separated:
        logger.error(
            "sing task separate failed{} song_id={} chunk_index={} key={}",
            log_id_suffix(request_id),
            song_id,
            chunk_index,
            key,
        )
        await execution_stage(request_id, "separate", "failed", "separation_returned_no_output")
        await callback(request_id, status="failed")
        return False
    await execution_stage(request_id, "separate", "completed")

    vocals, no_vocals = separated
    task_log("sing task separate completed{}", log_id_suffix(request_id))

    # 音色转换（SVC）
    task_log(
        "sing task running svc{} speaker={} key={}",
        log_id_suffix(request_id),
        speaker,
        key,
    )
    await execution_stage(request_id, "svc", "started")
    svc = await asyncify(inference)(
        vocals,
        speaker_cache_dir("svc", speaker, root=SING_ROOT),
        key=key,
        speaker=speaker,
        locker=gpu_locker,
    )
    if not svc:
        logger.error(
            "sing task svc failed{} song_id={} chunk_index={} speaker={} key={}",
            log_id_suffix(request_id),
            song_id,
            chunk_index,
            speaker,
            key,
        )
        await execution_stage(request_id, "svc", "failed", "svc_returned_no_output")
        await callback(request_id, status="failed")
        return False
    await execution_stage(request_id, "svc", "completed")
    task_log("sing task svc completed{}", log_id_suffix(request_id))

    # 混合人声和伴奏
    task_log("sing task mixing audio{}", log_id_suffix(request_id))
    await execution_stage(request_id, "mix", "started")
    result = await asyncify(mix)(svc, no_vocals, vocals, speaker_cache_dir("mix", speaker, root=SING_ROOT), svc.stem)
    if not result:
        logger.error(
            "sing task mix failed{} song_id={} chunk_index={}",
            log_id_suffix(request_id),
            song_id,
            chunk_index,
        )
        await execution_stage(request_id, "mix", "failed", "mix_returned_no_output")
        await callback(request_id, status="failed")
        return False
    await execution_stage(request_id, "mix", "completed")
    task_log("sing task mix completed{}", log_id_suffix(request_id))

    # 混音后合并混音结果
    finished = chunk_index == len(slices_list) - 1
    task_log(
        "sing task splicing result{} finished={} chunk_index={}",
        log_id_suffix(request_id),
        finished,
        chunk_index,
    )
    await execution_stage(request_id, "splice", "started")
    await asyncify(splice)(
        result,
        speaker_cache_dir("splices", speaker, root=SING_ROOT),
        finished,
        song_id,
        chunk_index,
        speaker,
        key=key,
    )
    await execution_stage(request_id, "splice", "completed")
    async with await anyio.open_file(result, "rb") as f:
        file = await f.read()
    task_log(
        "sing task sending callback{} bytes={} song_id={} chunk_index={} key={}",
        log_id_suffix(request_id),
        len(file),
        song_id,
        chunk_index,
        key,
    )
    await sing_audio_callback(request_id, file, song_id, chunk_index, key)
    task_log(
        "sing task completed{} song_id={} chunk_index={} key={}",
        log_id_suffix(request_id),
        song_id,
        chunk_index,
        key,
    )
    return True
