from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.media import execution
from app.media.store import (
    MediaTaskRecord,
    clear_media_task_store,
    get_record_by_request_id,
    record_from_dict,
    record_to_dict,
    store_task_record,
)
from app.workers.fast import request_tasks


def test_execution_records_stages_and_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution, "report_progress", AsyncMock(return_value=True))
    record = execution.register_execution("req-exec-1", "media.tts", metadata={"text_chars": 5})
    assert record is not None
    assert record.state == "queued"
    assert get_record_by_request_id("req-exec-1") is record

    asyncio.run(execution.execution_started("req-exec-1", "media.tts"))
    assert record.state == "running"
    assert record.started_at is not None

    asyncio.run(execution.execution_stage("req-exec-1", "synthesize", "started"))
    asyncio.run(execution.execution_stage("req-exec-1", "synthesize", "completed"))
    refreshed = get_record_by_request_id("req-exec-1")
    assert refreshed is not None
    assert [stage["stage"] for stage in refreshed.stages] == ["synthesize", "synthesize"]
    assert [stage["status"] for stage in refreshed.stages] == ["started", "completed"]

    execution.execution_finished("req-exec-1", succeeded=True)
    finished = get_record_by_request_id("req-exec-1")
    assert finished is not None
    assert finished.state == "succeeded"
    assert finished.finished_at is not None


def test_media_task_store_roundtrips_stages_and_request_lookup_in_memory() -> None:
    clear_media_task_store()
    record = MediaTaskRecord(
        task_id="task-tts-1",
        request_id="req-tts-1",
        capability="media.tts",
        state="running",
        provider_id="tts-worker",
        backend_id="tts-local",
        submitted_at=1.0,
        stages=[
            {"stage": "synthesize", "status": "started", "at": 2.0, "detail": None},
        ],
        updated_at=2.0,
    )
    restored = record_from_dict(record_to_dict(record))
    assert restored is not None
    assert restored.capability == "media.tts"
    assert restored.stages == record.stages
    assert restored.updated_at == 2.0

    store_task_record(record)
    assert get_record_by_request_id("req-tts-1") is record


def test_media_task_store_does_not_accept_unknown_capability() -> None:
    raw = {
        "task_id": "task-x",
        "request_id": "req-x",
        "capability": "media.unknown",
        "state": "queued",
        "provider_id": "p",
        "backend_id": "b",
        "submitted_at": 1.0,
    }
    assert record_from_dict(raw) is None


def test_report_progress_posts_stage_payload_with_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    execution.reset_progress_circuit()
    captured: list[dict] = []

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None, headers=None, **kwargs):
            captured.append({"url": url, "json": json, "headers": headers, "timeout": kwargs.get("timeout")})
            response = MagicMock(status_code=200)
            return response

    monkeypatch.setattr(execution.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(execution.settings, "callback_host", "127.0.0.1")
    monkeypatch.setattr(execution.settings, "callback_port", 8088)
    monkeypatch.setattr(execution.settings, "api_bearer_token", "secret-token")

    ok = asyncio.run(execution.report_progress("req-progress", stage="separate", status="started", detail="chunk"))

    assert ok is True
    assert captured == [
        {
            "url": "http://127.0.0.1:8088/pallas/api/internal/media-tasks/req-progress/progress",
            "json": {"stage": "separate", "status": "started", "detail": None},
            "headers": {"Authorization": "Bearer secret-token"},
            "timeout": 2.0,
        }
    ]


def test_failed_stage_reports_class_and_redacted_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    execution.reset_progress_circuit()
    captured: list[dict] = []

    async def fake_report(_request_id, **kwargs):
        captured.append(kwargs)
        return True

    monkeypatch.setattr(execution, "report_progress", fake_report)
    record = execution.register_execution("req-failure-detail", "media.sing")
    assert record is not None
    asyncio.run(execution.execution_started("req-failure-detail", "media.sing"))
    asyncio.run(
        execution.execution_stage(
            "req-failure-detail",
            "slice",
            "failed",
            "ffmpeg: bearer secret-token cannot decode input",
        )
    )

    assert captured[-1]["event"]["failure_class"] == "slice_failed"
    assert "secret-token" not in captured[-1]["event"]["failure_detail"]
    assert captured[-1]["event"]["failure_detail"].startswith("ffmpeg:")


def test_report_progress_skips_without_token_and_opens_circuit_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution.reset_progress_circuit()
    monkeypatch.setattr(execution.settings, "api_bearer_token", "")
    assert asyncio.run(execution.report_progress("req-no-token", stage="queued", status="completed")) is False

    monkeypatch.setattr(execution.settings, "api_bearer_token", "secret-token")
    calls = {"count": 0}

    class FailingClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *_args, **_kwargs):
            calls["count"] += 1
            raise RuntimeError("http://localhost?Authorization=Bearer secret-token")

    monkeypatch.setattr(execution.httpx, "AsyncClient", FailingClient)

    assert asyncio.run(execution.report_progress("req-fail", stage="queued", status="completed")) is False
    assert asyncio.run(execution.report_progress("req-fail", stage="download", status="started")) is False
    assert calls["count"] == 1


def test_request_task_records_download_stages_and_callback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    for name in ("pyncm_async", "pyncm_async.apis", "pyncm_async.apis.login"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    audio_path = tmp_path / "12345.mp3"
    audio_path.write_bytes(b"fake-audio")

    async def fake_download(_song_id: int):
        return audio_path

    async def fake_callback(request_id: str, **kwargs):
        execution.execution_finished(request_id, succeeded=kwargs.get("status") != "failed")

    progress = AsyncMock(return_value=True)
    monkeypatch.setattr(execution, "report_progress", progress)
    monkeypatch.setattr("app.media.services.ncm_loader.download", fake_download)
    monkeypatch.setattr(request_tasks, "callback", fake_callback)

    ok = asyncio.run(request_tasks._request_task_async("req-request-1", 12345))

    assert ok is True
    record = get_record_by_request_id("req-request-1")
    assert record is not None
    assert record.state == "succeeded"
    assert [stage["stage"] for stage in record.stages] == ["download", "download"]
    assert [stage["status"] for stage in record.stages] == ["started", "completed"]
    assert [call.kwargs["stage"] for call in progress.await_args_list] == ["download", "download"]
