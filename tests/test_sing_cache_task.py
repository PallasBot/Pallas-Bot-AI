from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from app.core.celery import celery_app
from app.media import sing_cache_paths


def load_sing_module(name: str, imports: pytest.MonkeyPatch):
    """直接加载被测模块，避免包入口导入完整的翻唱依赖或保留带替身的 worker。"""
    source = Path(__file__).parents[1] / "app/workers/sing" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"app.workers.sing.{name}", source)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    imports.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cache_cleanup(monkeypatch: pytest.MonkeyPatch):
    return load_sing_module("cache_cleanup", monkeypatch)


@pytest.fixture
def sing_tasks():
    dependencies = {
        "asyncer": SimpleNamespace(asyncify=None),
        "app.media.services.ncm_loader": SimpleNamespace(download=None),
        "app.media.sing.inference": SimpleNamespace(inference=None),
        "app.workers.sing.cache_paths": sing_cache_paths,
        "app.workers.sing.mixer": SimpleNamespace(mix=None, splice=None),
        "app.workers.sing.separater": SimpleNamespace(separate=None),
        "app.workers.sing.slicer": SimpleNamespace(slice_audio=None),
    }
    with pytest.MonkeyPatch.context() as imports:
        imports.setattr(celery_app, "task", MagicMock())
        for name, dependency in dependencies.items():
            imports.setitem(sys.modules, name, dependency)
        return load_sing_module("sing_tasks", imports)


def write_cache(path: Path, atime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"cache")
    os.utime(path, (atime, atime))
    return path


def test_cleanup_reads_policy_dynamically_and_deletes_expired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_cleanup
) -> None:
    now = datetime(2026, 8, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    old = now.timestamp() - 40 * 86400
    expired = write_cache(tmp_path / "ncm/1.mp3", old)
    policies = iter(({"song_cache_days": 30, "song_cache_size": 0}, {"song_cache_days": 60, "song_cache_size": 0}))
    monkeypatch.setattr(cache_cleanup, "get_sing_defaults", lambda: next(policies))

    first = cache_cleanup.cleanup_cache(root=tmp_path, now=now)
    assert expired in first.removed
    expired = write_cache(tmp_path / "ncm/1.mp3", old)
    second = cache_cleanup.cleanup_cache(root=tmp_path, now=now)
    assert expired.exists()
    assert second.removed == []


def test_cleanup_protects_recent_song_across_stages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_cleanup
) -> None:
    now = datetime(2026, 8, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    old = now.timestamp() - 60 * 86400
    recent = now.timestamp() - 60
    related = [
        write_cache(tmp_path / "ncm/9.mp3", old),
        write_cache(tmp_path / "slices/9_chunk0.mp3", old),
        write_cache(tmp_path / "hdemucs_mmi/9_chunk0/vocals.mp3", old),
        write_cache(tmp_path / "svc/pallas/9_chunk0_0key_pallas.wav", old),
        write_cache(tmp_path / "mix/pallas/9_chunk0_0key_pallas.mp3", old),
        write_cache(tmp_path / "splices/pallas/9_full_0key_pallas.mp3", recent),
    ]
    unrelated = write_cache(tmp_path / "ncm/8.mp3", old)
    monkeypatch.setattr(
        cache_cleanup,
        "get_sing_defaults",
        lambda: {"song_cache_days": 30, "song_cache_size": 1},
    )

    result = cache_cleanup.cleanup_cache(root=tmp_path, now=now)
    assert all(path.exists() for path in related)
    assert unrelated in result.removed
    assert result.protected_song_keys == ("9",)


def test_cleanup_size_zero_and_file_errors_continue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_cleanup
) -> None:
    now = datetime(2026, 8, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    old = now.timestamp() - 60 * 86400
    failed = write_cache(tmp_path / "splices/pallas/9_full_0key_pallas.mp3", now.timestamp())
    expired = write_cache(tmp_path / "ncm/9.mp3", old)
    skipped = write_cache(tmp_path / "mix/pallas/8_chunk0_0key_pallas.mp3", old)
    monkeypatch.setattr(
        cache_cleanup,
        "get_sing_defaults",
        lambda: {"song_cache_days": 30, "song_cache_size": 0},
    )
    original_stat = Path.stat
    original_unlink = Path.unlink

    def flaky_stat(path: Path, *args, **kwargs):
        if path == skipped:
            raise OSError("stat failed")
        return original_stat(path, *args, **kwargs)

    def flaky_unlink(path: Path, *args, **kwargs):
        if path == expired:
            raise OSError("unlink failed")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    result = cache_cleanup.cleanup_cache(root=tmp_path, now=now)
    assert failed.exists()
    assert expired in result.failed
    assert skipped in result.failed
    assert result.protected_song_keys == ()


def test_cleanup_scheduler_uses_shanghai_0415(cache_cleanup) -> None:
    trigger = cache_cleanup.cleanup_scheduler.get_job("sing-cache-cleanup").trigger
    assert str(trigger.timezone) == "Asia/Shanghai"
    assert str(trigger.fields[5]) == "4"
    assert str(trigger.fields[6]) == "15"


def test_find_stage_cache_prefers_speaker_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sing_tasks) -> None:
    root = tmp_path / "resource/sing"
    filename = "9_chunk1_0key_amiya.mp3"
    current = root / "mix/amiya" / filename
    legacy = root / "mix" / filename
    current.parent.mkdir(parents=True)
    current.write_bytes(b"current")
    legacy.write_bytes(b"legacy")
    scheduled: list[tuple[str, str, str]] = []

    monkeypatch.setattr(sing_tasks, "SING_ROOT", root)
    monkeypatch.setattr(sing_tasks.archive_legacy_cache_task, "delay", lambda *args: scheduled.append(args))

    assert sing_tasks.find_stage_cache("mix", "amiya", filename) == current
    assert scheduled == []


def test_find_stage_cache_falls_back_and_schedules_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sing_tasks
) -> None:
    root = tmp_path / "resource/sing"
    filename = "9_chunk1_0key_amiya.mp3"
    legacy = root / "mix" / filename
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    scheduled: list[tuple[str, str, str]] = []

    monkeypatch.setattr(sing_tasks, "SING_ROOT", root)
    monkeypatch.setattr(sing_tasks.archive_legacy_cache_task, "delay", lambda *args: scheduled.append(args))

    assert sing_tasks.find_stage_cache("mix", "amiya", filename) == legacy
    assert scheduled == [("mix", "amiya", str(legacy))]


def test_sing_task_prefers_speaker_splice_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sing_tasks) -> None:
    root = tmp_path / "resource/sing"
    filename = "9_full_0key_amiya.mp3"
    current = root / "splices/amiya" / filename
    legacy = root / "splices" / filename
    current.parent.mkdir(parents=True)
    current.write_bytes(b"current")
    legacy.write_bytes(b"legacy")
    callbacks: list[bytes] = []

    async def capture_callback(_request_id: str, audio: bytes, *_args) -> None:
        callbacks.append(audio)

    monkeypatch.setattr(sing_tasks, "SING_ROOT", root)
    monkeypatch.setattr(sing_tasks, "sing_audio_callback", capture_callback)

    assert asyncio.run(sing_tasks._sing_task_async("req", "amiya", 9, 30, 0, 0)) is True
    assert callbacks == [b"current"]


def test_sing_task_archives_legacy_splice_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sing_tasks) -> None:
    root = tmp_path / "resource/sing"
    legacy = root / "splices/9_full_0key_amiya.mp3"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    callbacks: list[bytes] = []
    scheduled: list[tuple[str, str, str]] = []

    async def capture_callback(_request_id: str, audio: bytes, *_args) -> None:
        callbacks.append(audio)

    monkeypatch.setattr(sing_tasks, "SING_ROOT", root)
    monkeypatch.setattr(sing_tasks, "sing_audio_callback", capture_callback)
    monkeypatch.setattr(sing_tasks.archive_legacy_cache_task, "delay", lambda *args: scheduled.append(args))

    assert asyncio.run(sing_tasks._sing_task_async("req", "amiya", 9, 30, 0, 0)) is True
    assert callbacks == [b"legacy"]
    assert scheduled == [("splices", "amiya", str(legacy))]


def test_cleanup_evicts_by_quota_priority_skips_hidden_and_prunes_empty_dirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_cleanup
) -> None:
    now = datetime(2026, 8, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    recent = now.timestamp() - 60

    def write_sized(rel: str, size: int, ts: float) -> Path:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        os.utime(path, (ts, ts))
        return path

    slice_file = write_sized("slices/10_chunk0.mp3", 100, recent)
    demucs_file = write_sized("hdemucs_mmi/10_chunk0/vocals.mp3", 100, recent)
    svc_file = write_sized("svc/pallas/10_chunk0_0key_pallas.wav", 100, recent)
    splice_file = write_sized("splices/pallas/10_full_0key_pallas.mp3", 100, recent)
    temp_file = write_sized("slices/.10_chunk0.abcd.tmp.mp3", 500, recent - 86400 * 90)

    monkeypatch.setattr(
        cache_cleanup,
        "get_sing_defaults",
        lambda: {"song_cache_days": 30, "song_cache_size": 0, "song_cache_max_gb": 0},
    )

    result = cache_cleanup.cleanup_cache(root=tmp_path, now=now, max_bytes_override=150)

    # 4 个有效文件共 400B，配额 150B → 必须按 slices -> hdemucs_mmi -> svc 顺序淘汰，保留 splices
    assert result.removed == [slice_file, demucs_file, svc_file]
    assert splice_file.exists()
    assert temp_file.exists()  # 隐藏临时文件绝不扫描或删除
    assert result.freed_bytes == 300
    assert not (tmp_path / "hdemucs_mmi/10_chunk0").exists()
    assert not (tmp_path / "svc/pallas").exists()
    assert (tmp_path / "hdemucs_mmi").is_dir()
    assert (tmp_path / "slices").is_dir()


def test_cleanup_uses_max_of_atime_and_mtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_cleanup) -> None:
    now = datetime(2026, 8, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    old = now.timestamp() - 60 * 86400
    recent = now.timestamp() - 60
    path = tmp_path / "ncm/42.mp3"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"audio")
    os.utime(path, (old, recent))

    monkeypatch.setattr(
        cache_cleanup,
        "get_sing_defaults",
        lambda: {"song_cache_days": 30, "song_cache_size": 0, "song_cache_max_gb": 0},
    )

    result = cache_cleanup.cleanup_cache(root=tmp_path, now=now)
    assert path.exists()
    assert result.removed == []


def test_cleanup_accounts_hardlinks_once_for_quota_and_freed_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache_cleanup
) -> None:
    now = datetime(2026, 8, 10, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    recent = now.timestamp() - 60

    legacy = tmp_path / "mix/12_chunk0_0key_pallas.mp3"
    archived = tmp_path / "mix/pallas/12_chunk0_0key_pallas.mp3"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    archived.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"x" * 100)
    os.link(legacy, archived)
    os.utime(legacy, (recent, recent))

    monkeypatch.setattr(
        cache_cleanup,
        "get_sing_defaults",
        lambda: {"song_cache_days": 30, "song_cache_size": 0, "song_cache_max_gb": 0},
    )

    # 同一物理文件占 100B，配额 120B 不应因两条硬链接重复计成 200B 而触发淘汰
    within_quota = cache_cleanup.cleanup_cache(root=tmp_path, now=now, max_bytes_override=120)
    assert within_quota.removed == []
    assert legacy.exists()
    assert archived.exists()

    # 配额 50B 时，必须删掉全部两个硬链接后才真正释放 100B
    over_quota = cache_cleanup.cleanup_cache(root=tmp_path, now=now, max_bytes_override=50)
    assert len(over_quota.removed) == 2
    assert over_quota.freed_bytes == 100
    assert not legacy.exists()
    assert not archived.exists()

    # 若外部还有未扫描到的硬链接（st_nlink=2），删掉扫描内过期路径：
    # 1) 不应虚报物理释放字节（freed_bytes=0）；
    # 2) 不应继续计入缓存配额而误删剩余 60B 新鲜缓存。
    outside = tmp_path / "outside_ref.mp3"
    inside = tmp_path / "ncm/99.mp3"
    fresh = tmp_path / "ncm/100.mp3"
    inside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(b"y" * 200)
    os.link(outside, inside)
    fresh.write_bytes(b"z" * 60)
    old = now.timestamp() - 60 * 86400
    os.utime(inside, (old, old))
    os.utime(fresh, (recent, recent))

    external_result = cache_cleanup.cleanup_cache(root=tmp_path, now=now, max_bytes_override=100)
    assert external_result.removed == [inside]
    assert external_result.freed_bytes == 0
    assert outside.exists()
    assert fresh.exists()
