from __future__ import annotations

from fastapi.testclient import TestClient

from app.http.factory import create_app


def test_liveness_skips_inventory(monkeypatch) -> None:
    client = TestClient(create_app(enabled_endpoints={"media_tasks"}))
    monkeypatch.setattr("app.media.runtime.media_task_runtime_status", lambda: 1 / 0)
    assert client.get("/live").json() == {"status": "ok"}


def test_health_and_api_health_alias_match() -> None:
    client = TestClient(create_app(enabled_endpoints={"media_tasks"}))
    root = client.get("/health")
    aliased = client.get("/api/health")
    assert root.status_code == 200
    assert aliased.status_code == 200
    assert root.json()["status"] == "ok"
    assert aliased.json() == root.json()
    assert "media_tasks" in root.json()
