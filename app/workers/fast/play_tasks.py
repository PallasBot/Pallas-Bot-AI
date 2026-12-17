import asyncio
import random
from pathlib import Path

import anyio

from app.core.celery import celery_app
from app.core.logger import log_id_suffix, logger
from app.media.execution import execution_stage, execution_started
from app.media.services.callback import callback
from app.workers.sing.cache_paths import speaker_cache_dir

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
    if song_dir.exists():
        if speaker:
            dirs = [speaker_cache_dir("splices", speaker)]
        else:
            dirs = [d for d in song_dir.iterdir() if d.is_dir()]
        for d in dirs:
            all_song.extend(str(s) for s in d.iterdir() if is_audio_file(s) and "_spliced0" not in s.name)
        if all_song:
            source = "splices"

    if not all_song:
        music_dir = Path(MUSIC_PATH)
        if music_dir.exists():
            all_song = [str(s) for s in music_dir.iterdir() if is_audio_file(s)]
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


async def _play_task_async(request_id: str, speaker: str = ""):
    try:
        logger.info("play task started{} speaker={}", log_id_suffix(request_id, label="request_id"), speaker or "<any>")
        await execution_started(request_id, "media.play")
        await execution_stage(request_id, "select_song", "started")
        rand_music, source = get_random_song(speaker)
        if not rand_music:
            logger.warning(
                "play task found no playable audio{} speaker={} splices_dir={} music_dir={}",
                log_id_suffix(request_id, label="request_id"),
                speaker or "<any>",
                SONG_PATH,
                MUSIC_PATH,
            )
            await execution_stage(request_id, "select_song", "failed")
            await callback(request_id, status="failed")
            return False
        await execution_stage(request_id, "select_song", "completed")

        progress_kwargs: dict = {}
        if "_spliced" in rand_music:
            splited = Path(rand_music).stem.split("_")
            song_id = splited[0]
            chunk_index = int(splited[1].replace("spliced", "")) + 1
            if "key" in rand_music:
                key_index = next((i for i, part in enumerate(splited) if "key" in part), None)
                if key_index is not None:
                    try:
                        key = int(splited[key_index].replace("key", ""))
                    except ValueError:
                        key = 0
                else:
                    key = 0
            else:
                key = 0
            progress_kwargs = {"song_id": song_id, "chunk_index": chunk_index, "key": key}
        logger.info(
            "play task selected audio{} speaker={} source={} path={} progress={}",
            log_id_suffix(request_id, label="request_id"),
            speaker or "<any>",
            source or "unknown",
            rand_music,
            progress_kwargs or {},
        )

        await execution_stage(request_id, "load_song", "started")
        try:
            async with await anyio.open_file(rand_music, "rb") as f:
                audio_content = await f.read()
        except Exception as exc:
            logger.exception(
                "play task failed to read audio{} path={} error={}",
                log_id_suffix(request_id, label="request_id"),
                rand_music,
                exc,
            )
            await execution_stage(request_id, "load_song", "failed")
            await callback(request_id, status="failed")
            return False
        await execution_stage(request_id, "load_song", "completed")

        logger.info(
            "play task sending audio callback{} path={} bytes={} progress={}",
            log_id_suffix(request_id, label="request_id"),
            rand_music,
            len(audio_content),
            progress_kwargs or {},
        )
        await callback(request_id, audio=audio_content, **progress_kwargs)
        logger.info("play task completed{} path={}", log_id_suffix(request_id, label="request_id"), rand_music)
        return True
    except Exception as exc:
        logger.exception("play task failed unexpectedly{} error={}", log_id_suffix(request_id, label="request_id"), exc)
        await callback(request_id, status="failed")
        return False
