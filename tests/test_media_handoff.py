"""Regression cases for shared reservations and observation-only reconciliation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from redis.exceptions import WatchError

from app.media import runtime, store
from app.media.execution import new_record, reserve_execution_submission
from app.media.runtime import submit_media_task
from app.schemas.media_task_api import MediaTaskSubmitRequest


def test_unavailable_shared_reservation_cannot_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: False)
    dispatch = MagicMock()
    monkeypatch.setattr("app.media.runtime.dispatch_sing_task", dispatch)
    result = submit_media_task(
        MediaTaskSubmitRequest(
            request_id="outage-1",
            capability="media.sing",
            caller={"bot_id": 1, "plugin": "sing"},
            payload={"speaker": "pallas", "song_id": 123},
        )
    )
    assert result.result_state == "failed"
    assert result.error.code == "reservation_unavailable"
    dispatch.assert_not_called()
    assert store.list_task_records() == []


def test_reservation_does_not_fall_back_to_process_local_cache() -> None:
    record = new_record("outage-2", "media.tts", {"text_chars": 5})
    with pytest.raises(RuntimeError, match="reservation"):
        reserve_execution_submission(record, arguments={"text": "private"})
    assert store.get_record_by_request_id("outage-2") is None


def test_reconciliation_keeps_missing_executor_ids(shared_ledger) -> None:
    record = new_record("orphan", "media.sing", {})
    record.submitted_at = record.updated_at = 1234
    store.reserve_task_record(record)
    assert [item.request_id for item in store.reconciliation_batch(2000)] == ["orphan"]


def test_shared_transaction_contention_exhaustion_fails_closed(monkeypatch):
    client = MagicMock()
    pipe = client.pipeline.return_value.__enter__.return_value
    pipe.get.return_value = None
    pipe.execute.side_effect = WatchError()
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: True)
    monkeypatch.setattr(store, "redis_client", lambda: client)
    record = new_record("contention", "media.tts", {})
    with pytest.raises(RuntimeError, match="reservation busy"):
        reserve_execution_submission(record, arguments={"text": "private"})
    assert pipe.execute.call_count == 5
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: False)
    assert store.list_task_records() == []


def test_old_queued_stage_is_dispatch_evidence(shared_ledger):
    record = new_record("legacy-queue", "media.sing", {})
    record.submitted_at = record.updated_at = 1000
    record.stages = [{"stage": "queued", "status": "completed", "at": 1005}]
    store.reserve_task_record(record)
    # Historical queued-stage evidence, despite no Celery ID, is not an orphan.
    runtime.refresh_sing_task_state(record, now=1300)
    assert store.get_record(record.task_id).state == "queued"
    runtime.refresh_sing_task_state(record, now=4700)
    actual = store.get_record(record.task_id)
    assert actual.state == "timeout"
    assert actual.error.code == "queue_timeout"
