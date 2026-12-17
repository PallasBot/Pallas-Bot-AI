from __future__ import annotations

import pytest

from app.core.config import settings
from app.media import execution, store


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
