import asyncio
import random
from pathlib import Path

import anyio

from app.core.celery import celery_app
from app.core.logger import log_id_suffix, logger
from app.media.execution import execution_failed, execution_stage, execution_started
from app.media.services.callback import callback
from app.media.sing_cache_paths import speaker_cache_dir

SONG_PATH = "resource/sing/splices/"
MUSIC_PATH = "resource/music/"
_AUDIO_SUFFIXES = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus"}


def is_audio_file(path: Path) -> bool:
    name = path.name
    if not path.is_file() or name.startswith(".") or name == ".gitignore":
        return False
    return path.suffix.lower() in _AUDIO_SUFFIXES


def get_random_song(speaker: str = ""):
    all_song = []
    source = None
    song_dir = Path(SONG_PATH)
    if song_dir.is_dir():
        if speaker:
            dirs = [speaker_cache_dir("splices", speaker)]
        else:
            dirs = [d for d in song_dir.iterdir() if d.is_dir()]
        for d in dirs:
            if not d.is_dir():
                continue
            try:
                all_song.extend(str(s) for s in d.iterdir() if is_audio_file(s) and "_spliced0" not in s.name)
            except FileNotFoundError:
                continue
        if all_song:
            source = "splices"

    if not all_song:
        music_dir = Path(MUSIC_PATH)
        if music_dir.is_dir():
            try:
                all_song = [str(s) for s in music_dir.iterdir() if is_audio_file(s)]
            except FileNotFoundError:
                all_song = []
            if all_song:
                source = "music"

    if not all_song:
        return None, None
    return random.choice(all_song), source


@celery_app.task(name="play")
def play_task(request_id: str, speaker: str = ""):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_play_task_async(request_id, speaker))
    finally:
        loop.close()


def _extract_progress_kwargs(audio_path: str) -> dict:
    if "_spliced" not in audio_path:
        return {}
    splited = Path(audio_path).stem.split("_")
    song_id = splited[0]
    chunk_index = int(splited[1].replace("spliced", "")) + 1
    key = 0
    if "key" in audio_path:
        key_index = next((i for i, part in enumerate(splited) if "key" in part), None)
        if key_index is not None:
            try:
                key = int(splited[key_index].replace("key", ""))
            except ValueError:
                key = 0
    return {"song_id": song_id, "chunk_index": chunk_index, "key": key}


async def _play_task_async(request_id: str, speaker: str = ""):
    try:
        logger.info("play task started{} speaker={}", log_id_suffix(request_id, label="request_id"), speaker or "<any>")
        await execution_started(request_id, "media.play")
        await execution_stage(request_id, "select_song", "started")
        rand_music, source = get_random_song(speaker)
        if not rand_music:
            logger.warning(
                "play task found no playable audio{} speaker={}",
                log_id_suffix(request_id, label="request_id"),
                speaker or "<any>",
            )
            await execution_stage(request_id, "select_song", "failed", "no_playable_audio")
            await callback(request_id, status="failed")
            return False
        await execution_stage(request_id, "select_song", "completed")

        await execution_stage(request_id, "load_song", "started")
        try:
            async with await anyio.open_file(rand_music, "rb") as f:
                audio_content = await f.read()
        except FileNotFoundError:
            # 选中后若恰好被后台缓存清理移除，尝试重新选歌一次
            retry_music, retry_source = get_random_song(speaker)
            if not retry_music or retry_music == rand_music:
                logger.error(
                    "play task failed to read audio{} error_type=FileNotFoundError",
                    log_id_suffix(request_id, label="request_id"),
                )
                await execution_stage(request_id, "load_song", "failed", "FileNotFoundError: audio removed")
                await callback(request_id, status="failed")
                return False
            rand_music, source = retry_music, retry_source
            try:
                async with await anyio.open_file(rand_music, "rb") as f:
                    audio_content = await f.read()
            except Exception as exc:
                logger.error(
                    "play task failed to read audio{} error_type={}",
                    log_id_suffix(request_id, label="request_id"),
                    type(exc).__name__,
                )
                await execution_stage(request_id, "load_song", "failed", f"{type(exc).__name__}: {exc}")
                await callback(request_id, status="failed")
                return False
        except Exception as exc:
            logger.error(
                "play task failed to read audio{} error_type={}",
                log_id_suffix(request_id, label="request_id"),
                type(exc).__name__,
            )
            await execution_stage(request_id, "load_song", "failed", f"{type(exc).__name__}: {exc}")
            await callback(request_id, status="failed")
            return False
        await execution_stage(request_id, "load_song", "completed")

        progress_kwargs = _extract_progress_kwargs(rand_music)
        logger.info(
            "play task selected audio{} speaker={} source={} progress={}",
            log_id_suffix(request_id, label="request_id"),
            speaker or "<any>",
            source or "unknown",
            progress_kwargs or {},
        )

        logger.info(
            "play task sending audio callback{} bytes={} progress={}",
            log_id_suffix(request_id, label="request_id"),
            len(audio_content),
            progress_kwargs or {},
        )
        await callback(request_id, audio=audio_content, **progress_kwargs)
        logger.info("play task completed{}", log_id_suffix(request_id, label="request_id"))
        return True
    except Exception as exc:
        logger.error(
            "play task failed unexpectedly{} error_type={}",
            log_id_suffix(request_id, label="request_id"),
            type(exc).__name__,
        )
        await execution_failed(request_id, exc)
        await callback(request_id, status="failed")
        return False
