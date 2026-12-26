from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from redis.exceptions import WatchError

from app.media import store
from app.media.store import (
    MediaTaskRecord,
    clear_media_task_store,
    get_record,
    load_task_record_from_redis,
    persist_task_record,
    record_from_dict,
    record_to_dict,
    store_task_record,
)


def test_record_roundtrip_dict() -> None:
    record = MediaTaskRecord(
        task_id="task-1",
        request_id="req-1",
        capability="media.sing",
        state="queued",
        provider_id="sing-worker",
        backend_id="sing-local",
        submitted_at=1.0,
        payload={"speaker": "pallas", "song_id": 1},
    )
    restored = record_from_dict(record_to_dict(record))
    assert restored is not None
    assert restored.task_id == "task-1"
    assert restored.capability == "media.sing"
    assert restored.payload == {"speaker": "pallas", "song_id": 1}


def test_store_and_get_from_memory() -> None:
    clear_media_task_store()
    record = MediaTaskRecord(
        task_id="task-2",
        request_id="req-2",
        capability="media.sing",
        state="queued",
        provider_id="sing-worker",
        backend_id="sing-local",
        submitted_at=2.0,
    )
    store_task_record(record)
    loaded = get_record("task-2")
    assert loaded is not None
    assert loaded.request_id == "req-2"


@patch("app.media.store.redis_task_store_enabled", return_value=True)
@patch("app.media.store.redis_client")
def test_persist_and_load_from_redis(mock_redis_client: MagicMock, mock_enabled: MagicMock) -> None:
    assert mock_enabled.return_value is True
    clear_media_task_store()
    client = MagicMock()
    mock_redis_client.return_value = client
    client.pipeline.return_value.__enter__.return_value = client
    stored: dict[str, str] = {}

    def _setex(key: str, _ttl: int, value: str) -> None:
        stored[key] = value

    client.setex.side_effect = _setex
    client.get.side_effect = stored.get

    record = MediaTaskRecord(
        task_id="task-3",
        request_id="req-3",
        capability="media.sing",
        state="succeeded",
        provider_id="sing-worker",
        backend_id="sing-local",
        submitted_at=3.0,
        data={"celery_task_id": "celery-1"},
    )
    persist_task_record(record)
    assert client.setex.called
    payload = json.loads(stored["media:task:task-3"])
    assert payload["state"] == "succeeded"
    loaded = load_task_record_from_redis("task-3")
    assert loaded is not None
    assert loaded.data == {"celery_task_id": "celery-1"}


def test_redis_inventory_survives_restart_and_supersedes_stale_api_cache(monkeypatch) -> None:
    records: dict[str, str] = {}
    client = MagicMock()
    client.pipeline.return_value.__enter__.return_value = client
    client.setex.side_effect = lambda key, _ttl, value: records.__setitem__(key, value)
    client.get.side_effect = records.get
    client.scan_iter.side_effect = lambda **_kwargs: (key for key in records if key.startswith("media:task:"))
    client.mget.side_effect = lambda keys: [records.get(key) for key in keys]
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: True)
    monkeypatch.setattr(store, "redis_client", lambda: client)

    initial = MediaTaskRecord(
        task_id="media-1",
        request_id="request-1",
        capability="media.tts",
        state="queued",
        provider_id="tts-worker",
        backend_id="tts-local",
        submitted_at=1,
        payload={"text_chars": 12, "text": "secret-input"},
    )
    store_task_record(initial)
    # Worker updates Redis, independently of the already cached API object.
    worker_result = record_from_dict(record_to_dict(initial))
    assert worker_result is not None
    worker_result.state = "succeeded"
    worker_result.finished_at = 2
    worker_result.stages = [{"stage": "synthesize", "status": "completed", "at": 2}]
    persist_task_record(worker_result)

    refreshed = get_record("media-1")
    assert refreshed is not None
    assert refreshed.state == "succeeded"
    assert refreshed.payload == {"text_chars": 12}
    clear_media_task_store()
    snapshot, source = store.list_task_snapshot()
    assert source == "redis"
    assert [(item.task_id, item.state) for item in snapshot] == [("media-1", "succeeded")]
    assert snapshot[0].stages[0]["stage"] == "synthesize"
    assert "secret-input" not in str(records)

    # Redis retention expiry must not resurrect a stale process cache.
    assert get_record("media-1") is not None
    records.pop("media:task:media-1")
    assert get_record("media-1") is None
    assert store.list_task_records() == []


def test_concurrent_worker_stage_merge_retries_from_latest_redis_record(monkeypatch) -> None:
    client = MagicMock()
    pipe = client.pipeline.return_value.__enter__.return_value
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: True)
    monkeypatch.setattr(store, "redis_client", lambda: client)
    record = MediaTaskRecord(
        task_id="test-merge",
        request_id="request-merge",
        capability="media.sing",
        state="running",
        provider_id="sing-worker",
        backend_id="sing-local",
        submitted_at=1,
        started_at=2,
    )
    first = json.dumps(record_to_dict(record))
    prior = {"stage": "download", "status": "completed", "at": 3}
    record.stages = [prior]
    second = json.dumps(record_to_dict(record))
    pipe.get.side_effect = [first, "test-merge", second, "test-merge"]
    pipe.execute.side_effect = [WatchError(), [True, True]]

    # Another worker won the first write. The retried transaction must append
    # our stage to the winner's persisted history, not overwrite that history.
    stage = {"stage": "slice", "status": "started", "at": 4}
    result = store.update_task_record("test-merge", append_stage=stage, state="running")
    assert result is not None
    assert result.stages == [
        {"stage": "download", "status": "completed", "at": 3.0, "detail": None},
        stage,
    ]
    assert pipe.execute.call_count == 2
    assert pipe.watch.call_count == 4


def test_terminal_record_does_not_reopen_and_ack_is_not_overwritten() -> None:
    record = MediaTaskRecord(
        task_id="terminal",
        request_id="terminal",
        capability="media.tts",
        state="succeeded",
        provider_id="tts-worker",
        backend_id="tts-local",
        submitted_at=1,
        finished_at=3,
        callback_state="acknowledged",
        callback_result_code="ok",
    )
    store_task_record(record)
    store.update_task_record(
        "terminal",
        state="running",
        append_stage={"stage": "synthesize", "status": "started", "at": 4},
        callback_state="rejected",
    )
    assert record.state == "succeeded"
    assert record.stages == []
    assert record.finished_at == 3
    assert record.callback_state == "acknowledged"
    assert record.callback_result_code == "ok"
