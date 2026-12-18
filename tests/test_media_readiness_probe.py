from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.http.factory import create_app
from app.media import assets, readiness


def _client():
    return TestClient(
        create_app(enabled_endpoints={"media_assets"}), headers={"Authorization": "Bearer test-api-token"}
    )


def test_readonly_probe_never_dispatches_or_calls_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readiness, "_queue_probe", lambda *a: pytest.fail("read-only queued task"))
    monkeypatch.setattr(readiness, "_callback_probe", lambda *a: pytest.fail("read-only callback"))
    response = _client().get("/v1/media/assets/readiness?capabilities=tts")
    assert response.status_code == 200
    evidence = response.json()
    assert evidence["expires_at"] is None
    assert evidence["capabilities"]["tts"]["checks"]["queue_consumer"]["status"] == "unknown"


def test_explicit_probe_routes_only_requested_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    challenge = "a" * 32

    def probe(queue, capabilities):
        calls.append((queue, capabilities))
        return {"status": "passed", "registered_capabilities": ["play"], "source": {"play": {"status": "passed"}}}

    def callback(value):
        assert value == challenge
        return {"status": "passed"}

    monkeypatch.setattr(readiness, "_queue_probe", probe)
    monkeypatch.setattr(readiness, "_callback_probe", callback)
    response = _client().post(
        "/v1/media/assets/readiness/probe", json={"capabilities": ["play"], "callback_probe_id": challenge}
    )
    assert response.status_code == 200
    body = response.json()
    assert calls == [("fast", ["play"])]
    assert body["capabilities"]["play"]["status"] == "passed"
    assert body["expires_at"] > body["checked_at"]


def test_callback_probe_uses_only_configured_route(monkeypatch: pytest.MonkeyPatch) -> None:
    challenge = "b" * 32
    client = MagicMock()
    response = client.__enter__.return_value.post.return_value
    response.status_code = 200
    response.json.return_value = {"ok": True, "probe_id": challenge}
    monkeypatch.setattr(readiness.httpx, "Client", lambda **kw: client)
    monkeypatch.setattr(settings, "callback_host", "127.0.0.1")
    monkeypatch.setattr(settings, "callback_port", 9876)
    assert readiness._callback_probe(challenge)["status"] == "passed"
    client.__enter__.return_value.post.assert_called_once_with(
        f"http://127.0.0.1:9876/pallas/api/internal/media-probe/{challenge}",
        headers={"Authorization": "Bearer test-api-token"},
    )


def test_callback_probe_mismatch_and_missing_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    response = client.__enter__.return_value.post.return_value
    response.status_code = 200
    response.json.return_value = {"ok": True, "probe_id": "wrong"}
    monkeypatch.setattr(readiness.httpx, "Client", lambda **kw: client)
    assert readiness._callback_probe(None)["status"] == "unknown"
    assert readiness._callback_probe("invalid")["status"] == "failed"
    client.__enter__.return_value.post.assert_not_called()
    assert readiness._callback_probe("c" * 32)["reason"] == "callback_probe_mismatch"


def test_authenticated_manifest_contains_deduped_pinned_assets() -> None:
    app = create_app(enabled_endpoints={"media_assets"})
    assert TestClient(app).get("/v1/media/assets/manifest").status_code == 401
    body = _client().get("/v1/media/assets/manifest?capabilities=sing,tts,sing").json()
    assert body["manifest_version"] == 1
    assert body["required_assets"] == ["sing_pallas", "sing_pretrain", "tts"]
    assert all(len(body["assets"][aid]["sha256"]) == 64 for aid in body["required_assets"])
    assert all(body["assets"][aid]["download_bytes"] > 0 for aid in body["required_assets"])
    assert body["asset_lock_version"] == 1


def test_static_preflight_manifest_matches_packaged_manifest() -> None:
    import json  # noqa: PLC0415

    assert json.loads((assets.REPO_ROOT / "resource/media-assets-manifest.json").read_text()) == assets._manifest()
