from __future__ import annotations

import math
import os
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
    tmp_path = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp.{audio_format}")
    try:
        segment.export(tmp_path, format=audio_format)
        os.replace(tmp_path, target)  # noqa: PTH105
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def slice_audio(path: Path, output_dir: Path, output_stem: str, audio_format: str = "mp3", size_ms: int = 40000):
    if size_ms <= 0:
        raise ValueError("size_ms must be positive")
    output_dir.mkdir(parents=True, exist_ok=True)
    audio_segment = AudioSegment.from_file(path)
    duration_ms = len(audio_segment)
    if duration_ms <= 0:
        return []

    total_chunks = math.ceil(duration_ms / size_ms)
    results = [output_dir / f"{output_stem}_chunk{i}.{audio_format}" for i in range(total_chunks)]
    if all(_nonempty_file(f) for f in results):
        for f in results:
            with suppress(OSError):
                os.utime(f, None)
        return results

    logger.debug("splitting audio stem={} duration_ms={} chunks={}", output_stem, duration_ms, total_chunks)
    for i in range(total_chunks):
        chunk = audio_segment[i * size_ms : (i + 1) * size_ms]
        _export_atomic(chunk, results[i], audio_format)

    return results
