"""Compatibility exports; shared cache paths do not require the singing runtime."""

from app.media.sing_cache_paths import (
    SING_ROOT,
    SPEAKER_STAGES,
    archive_legacy_cache,
    legacy_stage_path,
    speaker_cache_dir,
    stage_cache_path,
)

__all__ = [
    "SING_ROOT",
    "SPEAKER_STAGES",
    "archive_legacy_cache",
    "legacy_stage_path",
    "speaker_cache_dir",
    "stage_cache_path",
]
