from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.workers.fast import request_tasks


def test_request_task_callback_includes_song_id(monkeypatch: pytest.MonkeyPatch, song_download: AsyncMock) -> None:
    captured: dict = {}

    async def fake_callback(request_id: str, **kwargs):
        captured["request_id"] = request_id
        captured.update(kwargs)

    monkeypatch.setattr(request_tasks, "callback", fake_callback)

    ok = asyncio.run(request_tasks._request_task_async("req-song-1", 12345))

    assert ok is True
    song_download.assert_awaited_once_with(12345)
    assert captured["request_id"] == "req-song-1"
    assert captured["audio"] == b"fake-audio"
    assert captured["song_id"] == "12345"
    assert captured["chunk_index"] == 0
    assert captured["key"] == 0
