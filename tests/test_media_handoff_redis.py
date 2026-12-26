"""Opt-in, real isolated Redis tests. Never contact a configured/production Redis.

Run with PALLAS_TEST_REDIS_SERVER=/absolute/path/to/redis-server pytest -q
tests/test_media_handoff_redis.py. All broker acceptance is a counted fake;
no media/model execution, callback network or QQ is involved.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import redis
from billiard.exceptions import WorkerLostError

from app.media import execution, runtime, store

# Separate interpreter, independent process-local caches, real HTTP endpoint.
_API_PROCESS = """
import json
import os
import sys
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError
from app.http.factory import create_app
from app.media import execution, runtime, store
from app.core.config import settings

request_id, song_id, fault = sys.argv[1:]
execution.report_progress = AsyncMock(return_value=True)
client = store.redis_client()
# Fault injector at the Redis client boundary: real Redis transactions before
# lost replies, and a forced disconnect/error before unavailable commands.
if fault == "probe":
    store.redis_task_store_enabled = lambda: False
elif fault in {"transaction_before", "transaction_reply_lost"}:
    original_pipeline = client.pipeline
    def pipeline(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        original_execute = pipe.execute
        def execute(*args, **kwargs):
            if fault == "transaction_reply_lost":
                original_execute(*args, **kwargs)
            client.connection_pool.disconnect()
            raise ConnectionError("injected connection loss")
        pipe.execute = execute
        return pipe
    client.pipeline = pipeline

def dispatch(record, body):
    if fault == "crash_before_dispatch":
        os._exit(17)
    client.rpush("handoff-test:dispatches", record.request_id)
    if fault == "crash_after_dispatch":
        os._exit(18)
    if fault == "dispatch_reply_lost":
        raise ConnectionError("injected broker acknowledgement loss")
    if execution.attach_celery_task(record, "celery-" + record.request_id) is None:
        raise RuntimeError("dispatch unconfirmed")
runtime.dispatch_sing_task = dispatch
app = create_app(enabled_endpoints={"media_tasks"})
response = TestClient(app, headers={"Authorization": "Bearer test-api-token"}).post(
    "/v1/media/tasks",
    json={
        "request_id": request_id,
        "capability": "media.sing",
        "caller": {"bot_id": 1, "plugin": "sing"},
        "payload": {"speaker": "pallas", "song_id": int(song_id)},
    },
)
assert response.status_code == 200, response.text
print("HANDOFF_RESULT:" + json.dumps(response.json()))
"""


@pytest.fixture
def isolated_redis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    binary = os.environ.get("PALLAS_TEST_REDIS_SERVER")
    if not binary:
        pytest.skip("set PALLAS_TEST_REDIS_SERVER to opt in to an isolated local Redis")
    assert Path(binary).is_file()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"redis://127.0.0.1:{port}/0"
    proc = subprocess.Popen(
        [
            binary,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--dir",
            str(tmp_path),
            "--save",
            "",
            "--appendonly",
            "no",
            "--protected-mode",
            "yes",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = redis.from_url(url, socket_timeout=2, decode_responses=True)
    try:
        for _ in range(100):
            assert proc.poll() is None, "isolated Redis terminated during startup"
            try:
                if client.ping():
                    break
            except redis.RedisError:
                time.sleep(0.05)
        else:
            pytest.fail("isolated Redis did not start")
        monkeypatch.setattr(store, "redis_task_store_enabled", lambda: True)
        monkeypatch.setattr(store, "redis_client", lambda: client)
        yield client, url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        client.close()


def start_api(url: str, request_id: str, song_id: int = 1, fault: str = "") -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", _API_PROCESS, request_id, str(song_id), fault],
        env={**os.environ, "REDIS_URL": url, "PALLAS_AI_API_TOKEN": "test-api-token", "LOG_FILE_ENABLED": "false"},
        cwd=Path.cwd(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def finish_api(proc: subprocess.Popen, *, expected_exit: int = 0) -> dict | None:
    try:
        output, _ = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail("independent API did not finish")
    assert proc.returncode == expected_exit, output
    if expected_exit:
        return None
    return json.loads(
        next(line.split("HANDOFF_RESULT:", 1)[1] for line in output.splitlines() if line.startswith("HANDOFF_RESULT:"))
    )


def api(url: str, request_id: str, song_id: int = 1, fault: str = "") -> dict:
    result = finish_api(start_api(url, request_id, song_id, fault))
    assert result is not None
    return result


def dispatch_count(client, request_id: str) -> int:
    return client.lrange("handoff-test:dispatches", 0, -1).count(request_id)


def test_e02_independent_apis_same_id_and_conflict(isolated_redis):
    client, url = isolated_redis
    a = start_api(url, "e02")
    b = start_api(url, "e02")
    results = [finish_api(a), finish_api(b)]
    assert dispatch_count(client, "e02") == 1
    assert any(item["result_state"] == "accepted" for item in results)
    duplicate = api(url, "e02")
    assert duplicate["result_state"] == "accepted"
    assert dispatch_count(client, "e02") == 1
    conflict = api(url, "e02", song_id=2)
    assert conflict["error"]["code"] == "request_id_conflict"
    assert dispatch_count(client, "e02") == 1
    stored = store.get_record_by_request_id("e02")
    assert stored is not None
    assert stored.payload["song_id"] == 1
    assert stored.task_id == duplicate["task_id"]


def test_e02_concurrent_conflicting_payloads(isolated_redis):
    client, url = isolated_redis
    a = start_api(url, "e02-conflict", 7)
    b = start_api(url, "e02-conflict", 8)
    left, right = finish_api(a), finish_api(b)
    assert sorted([left["result_state"], right["result_state"]]) == ["accepted", "failed"]
    assert (
        next(item for item in [left, right] if item["result_state"] == "failed")["error"]["code"]
        == "request_id_conflict"
    )
    stored = store.get_record_by_request_id("e02-conflict")
    assert stored is not None
    assert stored.payload["song_id"] == (7 if left["result_state"] == "accepted" else 8)
    assert dispatch_count(client, "e02-conflict") == 1


@pytest.mark.parametrize("fault", ["probe", "transaction_before", "transaction_reply_lost"])
def test_e03_reservation_fault_stops_dispatch_and_recovery(isolated_redis, fault):
    client, url = isolated_redis
    failed = api(url, "e03", fault=fault)
    assert failed["error"]["code"] == "reservation_unavailable"
    assert dispatch_count(client, "e03") == 0
    recovered = api(url, "e03")
    if fault == "transaction_reply_lost":
        assert recovered["error"]["code"] == "dispatch_unknown"
        assert dispatch_count(client, "e03") == 0
    else:
        assert recovered["result_state"] == "accepted"
        assert dispatch_count(client, "e03") == 1
    api(url, "e03")
    assert dispatch_count(client, "e03") <= 1


@pytest.mark.parametrize(
    ("fault", "exit_code", "count"),
    [
        ("crash_before_dispatch", 17, 0),
        ("crash_after_dispatch", 18, 1),
    ],
)
def test_e04_api_process_crash_reservation_survives(isolated_redis, fault, exit_code, count):
    client, url = isolated_redis
    finish_api(start_api(url, "e04", fault=fault), expected_exit=exit_code)
    assert dispatch_count(client, "e04") == count
    record = store.get_record_by_request_id("e04")
    assert record is not None
    assert record.celery_task_id is None
    duplicate = api(url, "e04")
    assert duplicate["error"]["code"] == "dispatch_unknown"
    assert dispatch_count(client, "e04") == count
    if count:
        # True worker evidence with missing executor ID beats an orphan cutoff.
        execution.record_stage(
            "e04",
            "download",
            "started",
            event={
                "stage": "download",
                "status": "started",
                "at": record.submitted_at + 5,
                "event_id": "worker-event",
            },
        )
        runtime.refresh_sing_task_state(record, now=record.submitted_at + 130)
        assert store.get_record(record.task_id).state == "running"
        execution.execution_finished("e04", succeeded=True)
        assert store.get_record(record.task_id).state == "succeeded"
    else:
        runtime.refresh_sing_task_state(record, now=record.submitted_at + 130)
        assert store.get_record(record.task_id).state == "timeout"
        assert api(url, "e04")["result_state"] == "failed"
    assert dispatch_count(client, "e04") == count


def test_e04_dispatch_acknowledgement_loss_preserves_reservation(isolated_redis):
    client, url = isolated_redis
    response = api(url, "broker-loss", fault="dispatch_reply_lost")
    assert response["error"]["code"] == "dispatch_unknown"
    duplicate = api(url, "broker-loss")
    assert duplicate["error"]["code"] == "dispatch_unknown"
    assert dispatch_count(client, "broker-loss") == 1


def test_e05_deadlines_worker_lost_and_live_progress(isolated_redis, monkeypatch):
    _client, _url = isolated_redis

    def add(request_id, *, capability="media.sing", **changes):
        record = execution.new_record(request_id, capability, {})
        record.submitted_at = record.updated_at = 1000
        for key, value in changes.items():
            setattr(record, key, value)
        store.reserve_task_record(record)
        return record

    statuses = {"celery-lost": MagicMock(state="FAILURE", result=WorkerLostError("private exception"))}
    monkeypatch.setattr(
        runtime.celery_app, "AsyncResult", lambda task_id: statuses.get(task_id, MagicMock(state="PENDING"))
    )
    orphan = add("orphan")
    queued = add("queued", celery_task_id="celery-queued", dispatch_confirmed_at=1005)
    lost = add("lost", celery_task_id="celery-lost", started_at=1005, state="running")
    long = add("long", started_at=1005, state="running", last_progress_at=2900)
    no_result = add("no-result", started_at=1005, state="running", last_progress_at=1100)
    unknown_tts = add("tts", capability="media.tts", celery_task_id="celery-tts", started_at=1005, state="running")
    statuses["celery-tts"] = MagicMock(state="SUCCESS", result=None)
    for record in (orphan, queued, lost, long, no_result, unknown_tts):
        runtime.refresh_sing_task_state(record, now=3000)
    assert store.get_record(orphan.task_id).state == "timeout"
    assert store.get_record(queued.task_id).state == "queued"
    assert store.get_record(lost.task_id).failure_class == "worker_lost"
    assert "private exception" not in store.get_record(lost.task_id).error.message
    assert store.get_record(long.task_id).state == "running"
    assert store.get_record(no_result.task_id).state == "running"
    assert store.get_record(unknown_tts.task_id).state == "timeout"
    # A new real stage arriving immediately before the timeout transaction wins.
    stale = store.get_record(no_result.task_id)
    assert stale is not None
    execution.record_stage(
        "no-result",
        "svc",
        "completed",
        event={
            "stage": "svc",
            "status": "completed",
            "at": 3099,
            "event_id": "new-heartbeat",
        },
    )
    runtime.timeout_task_if_due(stale, now=3099)
    assert store.get_record(no_result.task_id).state == "running"
    runtime.refresh_sing_task_state(queued, now=4700)
    assert store.get_record(queued.task_id).error.code == "queue_timeout"
    execution.record_stage(
        "long",
        "svc",
        "completed",
        event={
            "stage": "svc",
            "status": "completed",
            "at": 5999,
            "event_id": "still-live",
        },
    )
    runtime.refresh_sing_task_state(long, now=6000)
    assert store.get_record(long.task_id).error.code == "execution_timeout"
    # Timeout is an observation, not a reopen or callback block.
    execution.execution_finished("long", succeeded=True)
    execution.record_callback_outcome("long", state="acknowledged", result_code="ok")
    late = store.get_record(long.task_id)
    assert late.state == "timeout"
    assert late.callback_state == "acknowledged"


def test_inventory_page_reads_only_requested_rows(isolated_redis, monkeypatch):
    client, _ = isolated_redis
    ids = []
    for index in range(12):
        record = execution.new_record(f"page-{index}", "media.tts", {})
        record.submitted_at = 100
        store.reserve_task_record(record)
        ids.append(record.task_id)
    ids.sort(reverse=True)
    read = MagicMock(wraps=client.mget)
    monkeypatch.setattr(client, "mget", read)
    page = runtime.list_media_tasks(offset=1, limit=2)
    assert page.total == 12
    assert [item.task_id for item in page.items] == ids[1:3]
    assert sum(len(call.args[0]) for call in read.call_args_list) == 2
    assert runtime.list_media_tasks(capability="media.tts", limit=1).total == 12
    assert runtime.list_media_tasks(request_id="page-9").total == 1
    client.delete(store._ORDER)
    assert runtime.list_media_tasks(limit=1).total == 12
    client.delete(store._ORDER, store._SUMMARY, store._EXPIRY, store._READY)
    assert runtime.list_media_tasks(limit=1).items[0].task_id == ids[0]
    client.delete(store.task_key(ids[0]))
    client.zadd(store._EXPIRY, {ids[0]: 0})
    assert runtime.list_media_tasks(limit=1).total == 11
    assert runtime.media_task_runtime_status().total_tasks == 11
    runtime.clear_media_task_runtime()


def test_e05_scan_page_tail_gets_checked(isolated_redis):
    client, _url = isolated_redis
    expected = set()
    for index in range(43):
        record = execution.new_record(f"scan-{index}", "media.tts", {})
        record.submitted_at = 100
        store.reserve_task_record(record)
        expected.add(record.task_id)
    checked = set()
    # Let each lease expire logically in the isolated test, without real waiting.
    for _ in range(10):
        batch = store.reconciliation_batch(2000)
        assert len(batch) <= 16
        checked.update(item.task_id for item in batch)
        client.delete("media:reconcile:lease")
        if checked == expected:
            break
    assert checked == expected


def test_e05_scan_disconnect_recovers_and_memory_is_not_authoritative(isolated_redis, monkeypatch):
    client, _url = isolated_redis
    record = execution.new_record("scan-outage", "media.sing", {})
    record.submitted_at = record.updated_at = 100
    store.reserve_task_record(record)
    original_scan = client.scan

    def disconnect(**_kwargs):
        client.connection_pool.disconnect()
        raise redis.ConnectionError("scan disconnected")

    monkeypatch.setattr(client, "scan", disconnect)
    with pytest.raises(redis.ConnectionError):
        store.reconciliation_batch(2000)
    assert client.get("media:reconcile:position") is None
    client.delete("media:reconcile:lease")
    monkeypatch.setattr(client, "scan", original_scan)
    assert [item.task_id for item in store.reconciliation_batch(2000)] == [record.task_id]

    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: False)
    assert store.list_task_snapshot()[1] == "memory"
    runtime.refresh_sing_task_state(record, now=2000)
    monkeypatch.setattr(store, "redis_task_store_enabled", lambda: True)
    assert store.get_record(record.task_id).state == "queued"
    runtime.refresh_sing_task_state(record, now=2000)
    assert store.get_record(record.task_id).state == "timeout"


def test_duplicate_progress_never_extends_shared_ttl_or_activity(isolated_redis):
    client, _url = isolated_redis
    record = execution.new_record("duplicate-progress", "media.sing", {})
    record.submitted_at = record.updated_at = 100
    store.reserve_task_record(record)
    event = {"stage": "svc", "status": "started", "at": 110, "event_id": "worker-1"}
    execution.record_stage(record.request_id, "svc", "started", event=event)
    client.expire(store.task_key(record.task_id), 10)
    client.expire(store.request_task_key(record.request_id), 10)
    execution.record_stage(record.request_id, "svc", "started", event={**event, "at": 999})
    execution.record_stage(record.request_id, "svc", "started", event={**event, "at": 1000, "event_id": "worker-2"})
    refreshed = store.get_record(record.task_id)
    assert refreshed is not None
    assert refreshed.last_progress_at == 110
    assert len(refreshed.stages) == 1
    assert client.pttl(store.task_key(record.task_id)) <= 10_000
    assert client.pttl(store.request_task_key(record.request_id)) <= 10_000


def test_actual_fast_worker_consumes_readiness_probe(isolated_redis, tmp_path: Path) -> None:
    """Real Redis broker/result + actual light worker; no model, no QQ, no external music."""
    _, url = isolated_redis
    env = {**os.environ, "REDIS_URL": url, "CELERY_TASK_PACKAGES": "fast", "LOG_FILE_ENABLED": "false"}
    logfile = tmp_path / "readiness-worker.log"
    with logfile.open("w+") as log:
        worker = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "celery",
                "-A",
                "app.core.celery:celery_app",
                "worker",
                "-P",
                "solo",
                "-Q",
                "fast",
                "-l",
                "INFO",
                "--without-gossip",
                "--without-mingle",
                "--without-heartbeat",
            ],
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            for _ in range(200):
                assert worker.poll() is None, logfile.read_text()
                if "startup summary:" in logfile.read_text():
                    break
                time.sleep(0.05)
            else:
                pytest.fail(logfile.read_text())
            api = r"""
from fastapi.testclient import TestClient
from app.http.factory import create_app
from app.core.config import settings
settings.api_bearer_token = 'probe-test-token'
client = TestClient(create_app(enabled_endpoints={'media_assets'}), headers={'Authorization':'Bearer probe-test-token'})
r = client.post('/v1/media/assets/readiness/probe', json={'capabilities':['play']})
assert r.status_code == 200, r.text
c = r.json()['capabilities']['play']['checks']
assert c['queue_consumer']['status'] == 'passed', r.text
assert c['capability_registered']['status'] == 'passed', r.text
assert c['callback']['status'] == 'unknown', r.text
print('REAL_QUEUE_PROBE_PASSED')
"""
            result = subprocess.run(
                [sys.executable, "-c", api], env=env, capture_output=True, text=True, timeout=20, check=False
            )
            assert result.returncode == 0, result.stdout + result.stderr + logfile.read_text()
            assert "REAL_QUEUE_PROBE_PASSED" in result.stdout
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
