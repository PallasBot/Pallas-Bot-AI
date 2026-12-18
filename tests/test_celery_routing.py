import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.media.services import sing as sing_mod


def test_sing_routes_to_media_queue(monkeypatch, shared_ledger) -> None:
    pytest.importorskip("app.workers.sing.sing_tasks")

    apply_async = MagicMock(return_value=SimpleNamespace(id="celery-sing-1"))
    monkeypatch.setattr(sing_mod, "ensure_sing_worker", lambda: None)
    monkeypatch.setattr("app.workers.sing.sing_task.apply_async", apply_async)

    task_id = asyncio.run(sing_mod.sing("req-1", "amiya", 123, 0, 0, 30))

    assert task_id == "celery-sing-1"
    _, kwargs = apply_async.call_args
    assert kwargs["queue"] == "media"


def test_play_routes_to_fast_queue(monkeypatch, shared_ledger) -> None:
    apply_async = MagicMock(return_value=SimpleNamespace(id="celery-play-1"))
    monkeypatch.setattr(sing_mod, "ensure_sing_worker", lambda: None)
    monkeypatch.setattr("app.workers.fast.play_task.apply_async", apply_async)

    request_id = asyncio.run(sing_mod.play("req-play-1", "amiya"))

    assert request_id == "req-play-1"
    _, kwargs = apply_async.call_args
    assert kwargs["queue"] == "fast"


def test_download_routes_to_fast_queue(monkeypatch, shared_ledger) -> None:
    apply_async = MagicMock(return_value=SimpleNamespace(id="celery-request-1"))
    monkeypatch.setattr(sing_mod, "ensure_sing_worker", lambda: None)
    monkeypatch.setattr("app.workers.fast.request_task.apply_async", apply_async)

    task_id = asyncio.run(sing_mod.download("req-2", 456))

    assert task_id == "celery-request-1"
    _, kwargs = apply_async.call_args
    assert kwargs["queue"] == "fast"


def test_fast_worker_registers_tasks_without_sing_dependencies() -> None:
    """A fast-only worker must not import the sing package to resolve a cache path."""
    script = """
import importlib.abc
import sys

class NoSing(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'app.workers.sing' or fullname.startswith('app.workers.sing.'):
            raise RuntimeError('fast worker must not import the optional sing runtime')

sys.meta_path.insert(0, NoSing())
from app.core.celery import celery_app
celery_app.loader.import_default_modules()
assert 'play' in celery_app.tasks and 'request' in celery_app.tasks
assert not any(name.startswith('app.workers.sing') for name in sys.modules)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "CELERY_TASK_PACKAGES": "fast"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
