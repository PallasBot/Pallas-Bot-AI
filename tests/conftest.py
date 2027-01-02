from __future__ import annotations

import os
import sys
from itertools import starmap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# 在导入任何 app.* 模块前强制禁用落盘日志，避免外部环境变量导致测试写入仓库 logs/app.log。
os.environ["LOG_FILE_ENABLED"] = "false"

import pytest

from app.core.config import settings
from app.core.logger import configure_logger
from app.media import execution, store

if settings.log_file_enabled:
    settings.log_file_enabled = False
    configure_logger()


@pytest.fixture(autouse=True)
def isolate_api_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "api_bearer_token", "test-api-token")


@pytest.fixture(autouse=True)
def isolate_media_task_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: False)
    store.clear_media_task_store()
    execution.reset_progress_circuit()
    yield
    store.clear_media_task_store()
    execution.reset_progress_circuit()


@pytest.fixture
def song_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncMock:
    """在点歌 worker 的延迟导入处替换下载器，避免加载本地登录态。"""
    audio = tmp_path / "12345.mp3"
    audio.write_bytes(b"fake-audio")
    download = AsyncMock(return_value=audio)
    monkeypatch.setitem(sys.modules, "app.media.services.ncm_loader", SimpleNamespace(download=download))
    return download


@pytest.fixture(autouse=True)
def real_report_progress(monkeypatch: pytest.MonkeyPatch):
    """任务测试不请求 Bot，仅上报协议测试显式调用原函数。"""
    report = execution.report_progress
    monkeypatch.setattr(execution, "report_progress", AsyncMock(return_value=True))
    return report


@pytest.fixture
def shared_ledger(monkeypatch: pytest.MonkeyPatch):
    """An explicit transaction double for tests that do not need a Redis server."""
    values: dict[str, str] = {}
    client = MagicMock()
    client.get.side_effect = values.get
    client.setex.side_effect = lambda key, _ttl, value: values.__setitem__(key, value) or True

    def set_value(key, value, *, nx=False, **_kwargs):
        if nx and key in values:
            return None
        values[key] = value
        return True

    client.set.side_effect = set_value
    client.delete.side_effect = lambda key: values.pop(key, None)
    client.scan_iter.side_effect = lambda **kwargs: (key for key in values if key.startswith(kwargs["match"][:-1]))
    client.scan.side_effect = lambda **kwargs: (0, list(client.scan_iter(match=kwargs["match"])))
    client.mget.side_effect = lambda keys: [values.get(key) for key in keys]

    def make_pipeline():
        pipe = MagicMock()
        pipe.__enter__.return_value = pipe
        pending = []
        pipe.get.side_effect = values.get
        pipe.setex.side_effect = lambda key, ttl, value: pending.append((key, ttl, value))
        pipe.execute.side_effect = lambda: list(starmap(client.setex, pending))
        return pipe

    client.pipeline.side_effect = make_pipeline
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: True)
    monkeypatch.setattr(store, "redis_client", lambda: client)
    return client
