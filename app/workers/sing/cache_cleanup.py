from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from operator import itemgetter
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler

from app.core.logger import logger
from app.media.models import get_sing_defaults

CACHE_STAGES = ("hdemucs_mmi", "mix", "ncm", "slices", "splices", "svc")
# 配额淘汰顺序：先回收可重建中间产物，最后才淘汰原始音源和最终拼接成品
EVICTION_STAGE_PRIORITY: dict[str, int] = {
    "slices": 0,
    "hdemucs_mmi": 1,
    "svc": 2,
    "mix": 3,
    "ncm": 4,
    "splices": 5,
}
SHANGHAI = ZoneInfo("Asia/Shanghai")
SONG_KEY_PATTERN = re.compile(r"^(\d+)(?:_|\.|$)")
_GIB = 1024**3


@dataclass
class CleanupResult:
    scanned: int = 0
    removed: list[Path] = field(default_factory=list)
    protected: list[Path] = field(default_factory=list)
    failed: list[Path] = field(default_factory=list)
    removed_dirs: list[Path] = field(default_factory=list)
    freed_bytes: int = 0
    protected_song_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class _CacheEntry:
    path: Path
    stage: str
    last_used: float
    size_bytes: int
    nlink: int
    file_id: tuple[int, int]
    key: str | None


def _file_identity(info) -> tuple[int, int]:
    # POSIX 下用 (st_dev, st_ino) 识别硬链接共享的同一物理文件；若 st_ino 为 0 则退化为对象唯一标识
    if info.st_ino:
        return (int(info.st_dev), int(info.st_ino))
    return (int(info.st_dev), id(info))


def song_key(path: Path, root: Path) -> str | None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = path
    candidates = [path.name]
    if relative.parts and relative.parts[0] == "hdemucs_mmi" and len(relative.parts) > 1:
        candidates.insert(0, relative.parts[1])
    for candidate in candidates:
        match = SONG_KEY_PATTERN.match(candidate)
        if match:
            return match.group(1)
    return None


def _is_hidden_or_temp(path: Path, stage_root: Path) -> bool:
    try:
        parts = path.relative_to(stage_root).parts
    except ValueError:
        parts = (path.name,)
    return any(part.startswith(".") for part in parts)


def _prune_empty_dirs(root: Path, stages: tuple[str, ...]) -> list[Path]:
    removed_dirs: list[Path] = []
    for stage in stages:
        stage_root = root / stage
        if not stage_root.is_dir() or stage_root.is_symlink():
            continue
        subdirs = sorted(
            (p for p in stage_root.rglob("*") if p.is_dir() and not p.is_symlink()),
            key=lambda p: len(p.parts),
            reverse=True,
        )
        for directory in subdirs:
            if directory == stage_root or _is_hidden_or_temp(directory, stage_root):
                continue
            try:
                if any(directory.iterdir()):
                    continue
                directory.rmdir()
            except OSError:
                continue
            removed_dirs.append(directory)
    return removed_dirs


def cleanup_cache(
    *,
    root: Path = Path("resource/sing"),
    now: datetime | None = None,
    max_bytes_override: int | None = None,
) -> CleanupResult:
    policy = get_sing_defaults()
    cache_days = int(policy["song_cache_days"])
    cache_size = int(policy["song_cache_size"])
    cache_max_gb = int(policy.get("song_cache_max_gb", 0) or 0)
    max_bytes = max_bytes_override if max_bytes_override is not None else cache_max_gb * _GIB
    current_time = (now or datetime.now(SHANGHAI)).timestamp()
    result = CleanupResult()
    entries: list[_CacheEntry] = []
    song_access: dict[str, float] = {}

    for stage in CACHE_STAGES:
        stage_root = root / stage
        if not stage_root.exists():
            continue
        for path in stage_root.glob("**/*.*"):
            if _is_hidden_or_temp(path, stage_root):
                continue
            result.scanned += 1
            try:
                info = path.stat()
            except OSError as exc:
                result.failed.append(path)
                logger.warning("sing cache stat failed: path={} error={}", path, exc)
                continue
            last_used = max(info.st_atime, info.st_mtime)
            key = song_key(path, root)
            entries.append(
                _CacheEntry(
                    path=path,
                    stage=stage,
                    last_used=last_used,
                    size_bytes=info.st_size,
                    nlink=max(1, int(getattr(info, "st_nlink", 1) or 1)),
                    file_id=_file_identity(info),
                    key=key,
                )
            )
            if key is not None:
                song_access[key] = max(song_access.get(key, 0.0), last_used)

    # 分别跟踪「缓存内剩余路径数（控制配额）」与「含外部硬链接的总链接数（控制真实磁盘释放）」：
    # - 缓存内同一 inode 只计一次配额，且所有缓存内路径移出后即不再占用缓存配额；
    # - 只有当包含外部硬链接在内的总链接数归零时，才计入实际释放字节 freed_bytes。
    cache_link_counts: dict[tuple[int, int], int] = {}
    total_link_counts: dict[tuple[int, int], int] = {}
    inode_sizes: dict[tuple[int, int], int] = {}
    for entry in entries:
        cache_link_counts[entry.file_id] = cache_link_counts.get(entry.file_id, 0) + 1
        total_link_counts[entry.file_id] = max(
            total_link_counts.get(entry.file_id, 0), cache_link_counts[entry.file_id], entry.nlink
        )
        inode_sizes.setdefault(entry.file_id, entry.size_bytes)

    def _account_unlinked(entry: _CacheEntry) -> tuple[int, int]:
        size = inode_sizes.get(entry.file_id, entry.size_bytes)
        cache_remaining = cache_link_counts.get(entry.file_id, 1) - 1
        if cache_remaining <= 0:
            cache_link_counts.pop(entry.file_id, None)
            inode_sizes.pop(entry.file_id, None)
            quota_delta = size
        else:
            cache_link_counts[entry.file_id] = cache_remaining
            quota_delta = 0

        total_remaining = total_link_counts.get(entry.file_id, 1) - 1
        if total_remaining <= 0:
            total_link_counts.pop(entry.file_id, None)
            freed_delta = size
        else:
            total_link_counts[entry.file_id] = total_remaining
            freed_delta = 0
        return quota_delta, freed_delta

    protected_keys = (
        tuple(key for key, _atime in sorted(song_access.items(), key=itemgetter(1), reverse=True)[:cache_size])
        if cache_size
        else ()
    )
    protected_set = set(protected_keys)
    result.protected_song_keys = protected_keys
    max_age = cache_days * 86400

    surviving: list[_CacheEntry] = []
    for entry in entries:
        if entry.key is not None and entry.key in protected_set:
            result.protected.append(entry.path)
            surviving.append(entry)
            continue
        if current_time - entry.last_used <= max_age:
            surviving.append(entry)
            continue
        try:
            entry.path.unlink()
        except OSError as exc:
            result.failed.append(entry.path)
            logger.warning("sing cache unlink failed: path={} error={}", entry.path, exc)
            surviving.append(entry)
            continue
        result.removed.append(entry.path)
        _quota_delta, freed_delta = _account_unlinked(entry)
        result.freed_bytes += freed_delta

    if max_bytes > 0:
        total_bytes = sum(inode_sizes.values())
        if total_bytes > max_bytes:
            eviction_candidates = sorted(
                surviving,
                key=lambda item: (
                    1 if (item.key is not None and item.key in protected_set) else 0,
                    EVICTION_STAGE_PRIORITY.get(item.stage, 99),
                    item.last_used,
                ),
            )
            for entry in eviction_candidates:
                if total_bytes <= max_bytes:
                    break
                try:
                    entry.path.unlink()
                except OSError as exc:
                    result.failed.append(entry.path)
                    logger.warning("sing cache quota unlink failed: path={} error={}", entry.path, exc)
                    continue
                quota_delta, freed_delta = _account_unlinked(entry)
                total_bytes -= quota_delta
                result.removed.append(entry.path)
                result.freed_bytes += freed_delta

    if result.removed:
        result.removed_dirs = _prune_empty_dirs(root, CACHE_STAGES)

    logger.info(
        "sing cache cleanup completed: scanned={} removed={} protected={} failed={} "
        "days={} size={} max_gb={} freed_mb={:.2f} dirs={}",
        result.scanned,
        len(result.removed),
        len(result.protected),
        len(result.failed),
        cache_days,
        cache_size,
        cache_max_gb,
        result.freed_bytes / (1024 * 1024),
        len(result.removed_dirs),
    )
    return result


cleanup_scheduler = BackgroundScheduler(timezone=SHANGHAI)
cleanup_scheduler.add_job(
    cleanup_cache,
    "cron",
    hour=4,
    minute=15,
    id="sing-cache-cleanup",
    replace_existing=True,
)
