from __future__ import annotations

import asyncio
import os
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydub import AudioSegment

from app.media.services import ncm_loader
from app.utils.download_tool import DownloadTools, is_valid_http_url
from app.workers.fast import play_tasks, request_tasks
from app.workers.sing import mixer, slicer


def test_download_tool_rejects_invalid_url(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail_session(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("should not open session for invalid url")

    monkeypatch.setattr("app.utils.download_tool.requests.Session", fail_session)
    assert is_valid_http_url(None) is False
    assert is_valid_http_url("") is False
    assert is_valid_http_url("ftp://example.com/a.mp3") is False
    assert is_valid_http_url("http://[::1") is False
    assert is_valid_http_url("http://example.com:99999/a.mp3") is False
    assert is_valid_http_url("https://example.com/a.mp3") is True
    assert DownloadTools.request_file(None) is None
    assert DownloadTools.request_file("http://[::1") is None
    assert DownloadTools.request_file("") is None
    assert called is False


def test_ncm_download_short_circuits_on_missing_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = 0

    @asynccontextmanager
    async def fake_session():
        yield

    async def fake_get_track_audio(_song_id: int) -> dict:
        nonlocal calls
        calls += 1
        return {"data": [{"url": None, "size": 1024}]}

    fetch = AsyncMock(side_effect=AssertionError("must not fetch when url is missing"))
    monkeypatch.setattr(ncm_loader, "ncm_request_session", fake_session)
    monkeypatch.setattr(ncm_loader.ncm.track, "GetTrackAudio", fake_get_track_audio)
    monkeypatch.setattr(ncm_loader, "_fetch_audio_async", fetch)

    path, reason = asyncio.run(ncm_loader.download_with_reason(67, folder=tmp_path))

    assert path is None
    assert reason == "url_unavailable"
    assert calls == 1
    fetch.assert_not_awaited()


def test_ncm_download_short_circuits_on_oversized_track(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = 0

    @asynccontextmanager
    async def fake_session():
        yield

    async def fake_get_track_audio(_song_id: int) -> dict:
        nonlocal calls
        calls += 1
        return {"data": [{"url": "https://cdn.example.com/big.mp3", "size": ncm_loader.MAX_AUDIO_BYTES + 1}]}

    monkeypatch.setattr(ncm_loader, "ncm_request_session", fake_session)
    monkeypatch.setattr(ncm_loader.ncm.track, "GetTrackAudio", fake_get_track_audio)

    path, reason = asyncio.run(ncm_loader.download_with_reason(68, folder=tmp_path))

    assert path is None
    assert reason == "file_too_large"
    assert calls == 1


def test_ncm_download_replaces_empty_cache_atomically(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stale = tmp_path / "99.mp3"
    stale.write_bytes(b"")

    @asynccontextmanager
    async def fake_session():
        yield

    async def fake_get_track_audio(_song_id: int) -> dict:
        return {"data": [{"url": "https://cdn.example.com/99.mp3", "size": 12}]}

    payload = b"ID3\x03\x00\x00\x00\x00\x00\x00abc"
    monkeypatch.setattr(ncm_loader, "ncm_request_session", fake_session)
    monkeypatch.setattr(ncm_loader.ncm.track, "GetTrackAudio", fake_get_track_audio)
    monkeypatch.setattr(ncm_loader, "_fetch_audio_async", AsyncMock(return_value=payload))

    replacements: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def capture_replace(src: Path, dst: Path) -> None:
        replacements.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(ncm_loader.os, "replace", capture_replace)

    path, reason = asyncio.run(ncm_loader.download_with_reason(99, folder=tmp_path))

    assert reason is None
    assert path == stale
    assert stale.read_bytes() == payload
    assert len(replacements) == 1
    assert replacements[0][0].parent == tmp_path
    assert replacements[0][0].name.startswith(".99.")
    assert not replacements[0][0].exists()


def test_request_task_reports_subreason_when_download_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    stages: list[tuple] = []
    callbacks: list[dict] = []

    async def fake_stage(request_id: str, stage: str, status: str = "completed", detail: str | None = None, **_kw):
        stages.append((request_id, stage, status, detail))

    async def fake_callback(request_id: str, **kwargs):
        callbacks.append({"request_id": request_id, **kwargs})

    async def fake_download_source(_song_id: int):
        return None, "url_unavailable"

    monkeypatch.setattr(request_tasks, "execution_started", AsyncMock())
    monkeypatch.setattr(request_tasks, "execution_stage", fake_stage)
    monkeypatch.setattr(request_tasks, "callback", fake_callback)
    monkeypatch.setattr(request_tasks, "_download_song_source", fake_download_source)

    ok = asyncio.run(request_tasks._request_task_async("req-ncm-none", 67))

    assert ok is False
    assert ("req-ncm-none", "download", "failed", "source_not_found: url_unavailable") in stages
    assert callbacks == [{"request_id": "req-ncm-none", "status": "failed"}]


def test_slice_audio_exact_multiple_and_autodetect_container(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1) 纯 WAV 路径无须外部 ffmpeg/ffprobe，验证 1200ms / 600ms 精确切 2 片且不硬编码输入 format
    source = tmp_path / "source.wav"
    AudioSegment.silent(duration=1200).export(source, format="wav")
    out_dir = tmp_path / "slices"

    from_file_calls: list[tuple[tuple, dict]] = []
    real_from_file = slicer.AudioSegment.from_file

    def spy_from_file(*args, **kwargs):
        from_file_calls.append((args, kwargs))
        return real_from_file(*args, **kwargs)

    monkeypatch.setattr(slicer.AudioSegment, "from_file", spy_from_file)
    results = slicer.slice_audio(source, out_dir, "song1", audio_format="wav", size_ms=600)

    assert len(results) == 2
    assert all(p.is_file() and p.stat().st_size > 0 for p in results)
    assert list(out_dir.glob("*.tmp.*")) == []
    assert from_file_calls == [((source,), {})]

    # 2) 环境具备 ffmpeg/ffprobe 时，额外验证 WAV 内容存成 .mp3 扩展名也能自动探测容器格式
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        mismatched = tmp_path / "mismatched.mp3"
        AudioSegment.silent(duration=1200).export(mismatched, format="wav")
        mismatched_results = slicer.slice_audio(
            mismatched, tmp_path / "slices_mp3", "song2", audio_format="wav", size_ms=600
        )
        assert len(mismatched_results) == 2
        assert all(p.is_file() and p.stat().st_size > 0 for p in mismatched_results)


def test_slice_audio_empty_returns_empty_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "empty.wav"
    source.write_bytes(b"placeholder")
    monkeypatch.setattr(slicer.AudioSegment, "from_file", lambda _p: AudioSegment.empty())

    assert slicer.slice_audio(source, tmp_path / "slices", "empty", audio_format="wav", size_ms=600) == []


def test_splice_keeps_previous_file_if_atomic_export_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "splices"
    out_dir.mkdir()
    prev = out_dir / "7_spliced0_0key_pallas.wav"
    incoming = tmp_path / "chunk1.wav"
    AudioSegment.silent(duration=300).export(prev, format="wav")
    AudioSegment.silent(duration=300).export(incoming, format="wav")

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(mixer.os, "replace", boom)

    with pytest.raises(OSError, match="disk full"):
        mixer.splice(incoming, out_dir, False, "7", 1, "pallas", key=0, audio_format="wav")

    assert prev.exists()
    assert list(out_dir.glob("*.tmp.*")) == []


def test_splice_replaces_atomically_and_removes_previous(tmp_path: Path) -> None:
    out_dir = tmp_path / "splices"
    out_dir.mkdir()
    prev = out_dir / "8_spliced0_0key_pallas.wav"
    incoming = tmp_path / "chunk1.wav"
    AudioSegment.silent(duration=300).export(prev, format="wav")
    AudioSegment.silent(duration=300).export(incoming, format="wav")

    merged = mixer.splice(incoming, out_dir, True, "8", 1, "pallas", key=0, audio_format="wav")

    assert merged == out_dir / "8_full_0key_pallas.wav"
    assert merged.is_file()
    assert merged.stat().st_size > 0
    assert not prev.exists()
    assert list(out_dir.glob("*.tmp.*")) == []


def test_request_task_uses_mocked_download_when_patched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_file = tmp_path / "111.mp3"
    fake_file.write_bytes(b"ok")
    mock_dl = AsyncMock(return_value=fake_file)
    monkeypatch.setitem(
        __import__("sys").modules,
        "app.media.services.ncm_loader",
        SimpleNamespace(download=mock_dl),
    )

    origin, reason = asyncio.run(request_tasks._download_song_source(111))

    assert origin == fake_file
    assert reason is None
    mock_dl.assert_awaited_once_with(111)


def test_acquire_song_lock_does_not_leak_when_waiter_cancelled() -> None:
    lock = threading.Lock()
    lock.acquire()

    async def scenario() -> None:
        async def waiter() -> None:
            async with ncm_loader._acquire_song_lock(lock):
                pass

        task = asyncio.create_task(waiter())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        lock.release()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert lock.acquire(blocking=False) is True
    lock.release()


def test_cached_audio_ready_does_not_unlink_empty_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")

    assert ncm_loader._cached_audio_ready(empty) is False
    assert empty.exists()


def test_fetch_audio_async_enforces_max_bytes_and_total_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class SlowOrBigResponse:
        def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
            self.status_code = 200
            self.headers: dict[str, str] = {}
            self._chunks = chunks
            self._delay = delay

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size: int = 65536):
            for chunk in self._chunks:
                if self._delay:
                    await asyncio.sleep(self._delay)
                yield chunk

    class FakeAsyncClient:
        def __init__(self, response: SlowOrBigResponse) -> None:
            self._response = response

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, _method: str, _url: str, **_kwargs):
            return self._response

    # 超出累计 max_bytes 时中止流读取并返回 None
    big_resp = SlowOrBigResponse([b"a" * 6, b"b" * 6])
    monkeypatch.setattr(ncm_loader.httpx, "AsyncClient", lambda **_kw: FakeAsyncClient(big_resp))
    assert asyncio.run(ncm_loader._fetch_audio_async("https://cdn.example.com/a.mp3", max_bytes=10)) is None

    # 慢流超过总时限时通过 asyncio.timeout 及时返回 None
    slow_resp = SlowOrBigResponse([b"a", b"b"], delay=0.2)
    monkeypatch.setattr(ncm_loader.httpx, "AsyncClient", lambda **_kw: FakeAsyncClient(slow_resp))
    assert asyncio.run(ncm_loader._fetch_audio_async("https://cdn.example.com/a.mp3", max_seconds=0.05)) is None


def test_play_random_song_falls_back_when_speaker_dir_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    splices_root = tmp_path / "splices"
    splices_root.mkdir()
    music_root = tmp_path / "music"
    music_root.mkdir()
    fallback_song = music_root / "bg.mp3"
    fallback_song.write_bytes(b"music")

    monkeypatch.setattr(play_tasks, "SONG_PATH", str(splices_root))
    monkeypatch.setattr(play_tasks, "MUSIC_PATH", str(music_root))
    monkeypatch.setattr(play_tasks, "speaker_cache_dir", lambda _stage, spk: splices_root / spk)

    selected, source = play_tasks.get_random_song("removed_speaker")
    assert selected == str(fallback_song)
    assert source == "music"


def test_acquire_song_lock_releases_when_cancelled_after_thread_acquired(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.Lock()

    async def scenario() -> None:
        async def fake_to_thread(fn, *args, **kwargs):
            # 模拟后台线程已成功拿到锁并返回，但事件循环恢复协程前协程被取消
            assert fn(*args, **kwargs) is True
            raise asyncio.CancelledError

        monkeypatch.setattr(ncm_loader.asyncio, "to_thread", fake_to_thread)
        with pytest.raises(asyncio.CancelledError):
            async with ncm_loader._acquire_song_lock(lock):
                pass

    asyncio.run(scenario())
    assert lock.acquire(blocking=False) is True
    lock.release()


def test_play_task_reselect_uses_final_audio_progress(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing_splice = tmp_path / "10_spliced2_0key_pallas.mp3"
    fallback = tmp_path / "bg.mp3"
    fallback.write_bytes(b"music-bytes")

    picks = iter([(str(missing_splice), "splices"), (str(fallback), "music")])
    captured: list[dict] = []

    async def fake_callback(request_id: str, **kwargs):
        captured.append({"request_id": request_id, **kwargs})

    monkeypatch.setattr(play_tasks, "get_random_song", lambda _spk="": next(picks))
    monkeypatch.setattr(play_tasks, "callback", fake_callback)

    ok = asyncio.run(play_tasks._play_task_async("req-play-reselect", "pallas"))

    assert ok is True
    assert captured == [{"request_id": "req-play-reselect", "audio": b"music-bytes"}]
