from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.media.execution import elapsed_media_ms, execution_started, register_execution
from app.media.services import callback as callback_mod
from app.media.store import MediaTaskRecord, get_record_by_request_id, record_to_dict, store_task_record


def test_should_retry_callback_skips_read_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []

    def capture_warning(msg: str, *args, **kwargs) -> None:
        warnings.append(msg.format(*args) if args else msg)

    monkeypatch.setattr(callback_mod.logger, "warning", capture_warning)
    assert callback_mod.should_retry_callback(httpx.ReadTimeout("timed out")) is False
    assert warnings
    assert "ReadTimeout" in warnings[0]
    assert "skip retry" in warnings[0]


def test_should_retry_callback_allows_connect_error() -> None:
    assert callback_mod.should_retry_callback(httpx.ConnectError("boom")) is True


def test_should_retry_callback_skips_when_token_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(callback_mod.settings, "api_bearer_token", "")
    assert callback_mod.should_retry_callback(httpx.ConnectError("boom")) is False


def test_should_retry_callback_skips_4xx() -> None:
    request = httpx.Request("POST", "http://localhost/callback/x")
    response = httpx.Response(404, request=request)
    err = httpx.HTTPStatusError("nf", request=request, response=response)
    assert callback_mod.should_retry_callback(err) is False


def test_should_retry_callback_skips_ambiguous_5xx() -> None:
    request = httpx.Request("POST", "http://localhost/callback/x")
    response = httpx.Response(502, request=request)
    err = httpx.HTTPStatusError("bad", request=request, response=response)
    assert callback_mod.should_retry_callback(err) is False


def test_resolve_callback_timeout_respects_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(callback_mod.settings, "callback_timeout", 10)
    monkeypatch.setattr(callback_mod.settings, "callback_file_timeout", 180)
    assert callback_mod.resolve_callback_timeout(use_file_timeout=False) == 10
    assert callback_mod.resolve_callback_timeout(use_file_timeout=True) == 180


def test_send_callback_uses_explicit_file_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(callback_mod.settings, "callback_timeout", 10)
    monkeypatch.setattr(callback_mod.settings, "callback_file_timeout", 180)
    monkeypatch.setattr(callback_mod.settings, "api_bearer_token", "secret-token")

    captured: dict = {}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, data=None, files=None, **kwargs):
            captured["timeout"] = kwargs.get("timeout")
            captured["files"] = files
            captured["headers"] = kwargs.get("headers")
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json = MagicMock(return_value={"message": "ok"})
            return resp

    monkeypatch.setattr(callback_mod.httpx, "AsyncClient", FakeClient)

    inner = getattr(callback_mod.send_callback, "__wrapped__", callback_mod.send_callback)
    result = asyncio.run(
        inner(
            "http://localhost/callback/x",
            {"status": "success"},
            files={"file": b"audio"},
            use_file_timeout=True,
        )
    )

    assert result == {"message": "ok"}
    assert captured["timeout"] == 180
    assert captured["files"] == {"file": b"audio"}
    assert captured["headers"] == {"Authorization": "Bearer secret-token"}


def test_send_callback_default_timeout_without_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(callback_mod.settings, "callback_timeout", 10)
    monkeypatch.setattr(callback_mod.settings, "callback_file_timeout", 180)
    monkeypatch.setattr(callback_mod.settings, "api_bearer_token", "secret-token")

    captured: dict = {}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, data=None, files=None, **kwargs):
            captured["timeout"] = kwargs.get("timeout")
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json = MagicMock(return_value={"message": "ok"})
            return resp

    monkeypatch.setattr(callback_mod.httpx, "AsyncClient", FakeClient)
    inner = getattr(callback_mod.send_callback, "__wrapped__", callback_mod.send_callback)
    # 即使误传 files，未显式 use_file_timeout=True 时仍用短超时
    asyncio.run(inner("http://localhost/callback/x", {"status": "success"}, files={"file": b"x"}))
    assert captured["timeout"] == 10


@pytest.mark.parametrize("status", ["success", "failed"])
def test_callback_sends_bearer_for_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    monkeypatch.setattr(callback_mod.settings, "api_bearer_token", "secret-token")
    captured: list[dict] = []

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, _url, data=None, **kwargs):
            captured.append({"data": data, **kwargs})
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json = MagicMock(return_value={"message": "ok"})
            return resp

    monkeypatch.setattr(callback_mod.httpx, "AsyncClient", FakeClient)
    asyncio.run(callback_mod.callback("req-auth", status=status, text="result"))
    assert captured[0]["headers"] == {"Authorization": "Bearer secret-token"}


def test_send_callback_refuses_missing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(callback_mod.settings, "api_bearer_token", "")
    calls: list[None] = []

    class FakeClient:
        async def __aenter__(self):
            calls.append(None)
            return self

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(callback_mod.httpx, "AsyncClient", FakeClient)
    inner = getattr(callback_mod.send_callback, "__wrapped__", callback_mod.send_callback)
    with pytest.raises(RuntimeError, match="not configured"):
        asyncio.run(inner("http://localhost/callback/x", {"status": "failed"}))
    assert not calls


def test_callback_error_log_does_not_include_exception_message(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []

    async def fail(*_args, **_kwargs):
        raise RuntimeError("secret-token in request headers")

    def capture_error(message: str, *args, **_kwargs) -> None:
        messages.append(message.format(*args) if args else message)

    monkeypatch.setattr(callback_mod, "send_callback", fail)
    monkeypatch.setattr(callback_mod.logger, "error", capture_error)
    asyncio.run(callback_mod.callback("req-auth-log", status="failed"))
    assert messages
    assert "RuntimeError" in messages[0]
    assert "secret-token" not in messages[0]


def test_media_execution_and_callback_ack_are_separate_and_private(monkeypatch: pytest.MonkeyPatch) -> None:
    register_execution("req-media-result", "media.tts", metadata={"text_chars": 8, "text": "private-prompt"})
    asyncio.run(execution_started("req-media-result", "media.tts"))
    send = AsyncMock(return_value={"message": "failed", "other": "secret-response"})
    monkeypatch.setattr(callback_mod, "send_callback", send)
    asyncio.run(
        callback_mod.callback("req-media-result", text="private-output", audio=b"binary-data", status="success")
    )

    record = get_record_by_request_id("req-media-result")
    assert record is not None
    assert record.state == "succeeded"
    assert record.callback_state == "acknowledged"
    assert record.callback_result_code == "failed"
    assert record.data == {"file_size": 11}
    assert "private-prompt" not in str(record_to_dict(record))
    assert "private-output" not in str(record_to_dict(record))
    assert "binary-data" not in str(record_to_dict(record))
    assert "secret-response" not in str(record_to_dict(record))


def test_callback_read_timeout_marks_unknown_not_media_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    register_execution("req-media-timeout", "media.play")
    monkeypatch.setattr(callback_mod, "send_callback", AsyncMock(side_effect=httpx.ReadTimeout("unknown")))
    asyncio.run(callback_mod.callback("req-media-timeout", audio=b"abc"))

    record = get_record_by_request_id("req-media-timeout")
    assert record is not None
    assert record.state == "succeeded"
    assert record.callback_state == "unknown"


def test_media_callback_adds_safe_summary(monkeypatch: pytest.MonkeyPatch, shared_ledger) -> None:
    store_task_record(
        MediaTaskRecord(
            task_id="media-1",
            request_id="req-summary",
            capability="media.tts",
            state="failed",
            provider_id="tts-worker",
            backend_id="tts-local",
            submitted_at=10.0,
            started_at=12.0,
            finished_at=72.0,
            failure_class="provider_unavailable",
            payload={"text": "secret"},
        )
    )
    send = AsyncMock(return_value={"message": "failed"})
    monkeypatch.setattr(callback_mod, "send_callback", send)
    asyncio.run(callback_mod.callback("req-summary", status="failed"))
    assert send.await_args.args[1] == {
        "status": "failed",
        "remote_task_id": "media-1",
        "queue_wait_ms": "2000",
        "task_runtime_ms": "60000",
        "failure_class": "provider_unavailable",
    }
    assert elapsed_media_ms(5.0, 4.0) is None
    assert elapsed_media_ms(5.0, float("inf")) is None


def test_memory_only_observation_does_not_invent_shared_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    register_execution("memory-only", "media.tts", metadata={"text_chars": 8})
    asyncio.run(execution_started("memory-only", "media.tts"))
    send = AsyncMock(return_value={"message": "ok"})
    monkeypatch.setattr(callback_mod, "send_callback", send)
    asyncio.run(callback_mod.callback("memory-only", status="success", audio=b"abc"))
    assert send.await_args.args[1] == {"status": "success"}
