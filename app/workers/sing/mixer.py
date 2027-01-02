from __future__ import annotations

import os
import shutil
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING

from pydub import AudioSegment

from app.core.logger import logger

if TYPE_CHECKING:
    from pathlib import Path


def _nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _export_atomic(segment: AudioSegment, target: Path, audio_format: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp.{audio_format}")
    try:
        segment.export(tmp_path, format=audio_format)
        os.replace(tmp_path, target)  # noqa: PTH105
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _copy_atomic(src: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp{target.suffix}")
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, target)  # noqa: PTH105
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def mix(vocals: Path, no_vocals: Path, origin_vocals: Path, output_dir: Path, output_stem: str, extension: str = "mp3"):
    path = output_dir / f"{output_stem}.{extension}"
    if _nonempty_file(path):
        with suppress(OSError):
            os.utime(path, None)
        return path

    if not _nonempty_file(vocals) or not _nonempty_file(no_vocals):
        return None

    # 自动增益
    origin_vocals_audio = AudioSegment.from_file(origin_vocals)
    origin_db = origin_vocals_audio.dBFS
    vocals_audio = AudioSegment.from_file(vocals)
    vocals_db = vocals_audio.dBFS
    vocals_audio = vocals_audio.apply_gain(origin_db - vocals_db)

    # 混合
    no_vocals_audio = AudioSegment.from_file(no_vocals)
    mix_audio = vocals_audio.overlay(no_vocals_audio)

    # 保存
    _export_atomic(mix_audio, path, extension)

    if not _nonempty_file(path):
        return None

    return path


def splice(
    input_song: Path,
    output_dir: Path,
    finished: bool,
    song_id: str,
    chunk_index: int,
    speaker: str,
    key: int = 0,
    audio_format: str = "mp3",
):
    output_dir.mkdir(parents=True, exist_ok=True)
    # 随机播放的时候要根据文件名判断进度，这个文件名之后改的话要注意下
    last_file_path = output_dir / f"{song_id}_spliced{chunk_index - 1}_{key}key_{speaker}.{audio_format}"
    now_file_path = output_dir / f"{song_id}_spliced{chunk_index}_{key}key_{speaker}.{audio_format}"

    if finished:
        now_file_path = output_dir / f"{song_id}_full_{key}key_{speaker}.{audio_format}"

    if chunk_index == 0:
        if _nonempty_file(input_song) and not _nonempty_file(now_file_path):
            _copy_atomic(input_song, now_file_path)
        return now_file_path

    # 不是第一段且没有能接的文件，过
    if not _nonempty_file(last_file_path):
        return now_file_path

    # 合并
    logger.debug("splicing audio song_id={} chunk_index={} speaker={}", song_id, chunk_index, speaker)
    output_audio = AudioSegment.from_file(last_file_path)
    if _nonempty_file(input_song):
        output_audio += AudioSegment.from_file(input_song)
    # 先原子落盘，确认成功后再删前一片
    _export_atomic(output_audio, now_file_path, audio_format)

    with suppress(OSError):
        last_file_path.unlink(missing_ok=True)

    return now_file_path
