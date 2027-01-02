import os
import signal
from unittest.mock import Mock, call

import pytest

from app import runtime_ctl as ctl


@pytest.mark.parametrize("windows", [True, False])
@pytest.mark.parametrize("name", ["api", "media", "fast"])
def test_launch(monkeypatch, tmp_path, windows, name):
    keys = ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME")
    for key in keys:
        monkeypatch.setenv(key, "foreign")
    monkeypatch.setattr(ctl, "WINDOWS", windows)
    popen = Mock()
    monkeypatch.setattr(ctl.subprocess, "Popen", popen)
    pidfile = tmp_path / f"{name}.pid"
    ctl.launch(name, pidfile, tmp_path / "out.log")
    args = popen.call_args.args[0]
    opts = popen.call_args.kwargs
    assert not set(keys).intersection(opts["env"])
    assert opts["cwd"] == ctl.ROOT
    assert not opts.get("shell")
    if windows:
        assert opts["creationflags"] == 0x08000200
    else:
        assert opts["start_new_session"]
    if name == "api":
        assert args[-3:] == ["-m", "app.run_api_with_pid", str(pidfile)]
    else:
        assert args[1:6] == ["-m", "celery", "-A", "app.core.celery", "worker"]
        assert args[args.index("-Q") + 1] == name
        assert f"--pidfile={pidfile}" in args
        assert opts["env"]["CELERY_TASK_PACKAGES"] == ("fast" if name == "fast" else "sing,tts,chat")


@pytest.mark.parametrize(
    ("alive", "expected"),
    [([True, False], [False]), ([True, True, False], [False, True]), ([True, True, True], [False, True])],
)
def test_stop(monkeypatch, tmp_path, alive, expected):
    pidfile = tmp_path / "api.pid"
    pidfile.write_text("123")
    proc = Mock(pid=123)
    monkeypatch.setattr(ctl, "service_process", Mock(return_value=proc))
    monkeypatch.setattr(ctl, "pid_alive", Mock(side_effect=alive))
    monkeypatch.setattr(ctl, "send_stop", stop := Mock())
    monkeypatch.setenv("PALLAS_STOP_WAIT_SEC", "0")
    monkeypatch.setattr(ctl, "FORCE_WAIT", 0)
    assert ctl.stop_one("api", pidfile) == (not alive[-1])
    assert pidfile.exists() == alive[-1]
    assert stop.call_args_list == [call(123, force=f) for f in expected]


def test_native_stop(monkeypatch):
    monkeypatch.setattr(ctl, "WINDOWS", True)
    monkeypatch.setattr(ctl.subprocess, "run", run := Mock())
    ctl.send_stop(123, force=False)
    assert run.call_args.args[0] == ["taskkill", "/PID", "123", "/T"]
    ctl.send_stop(123, force=True)
    assert "/F" in run.call_args.args[0]
    monkeypatch.setattr(ctl, "WINDOWS", False)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(os, "killpg", kill := Mock(), raising=False)
    ctl.send_stop(123, force=False)
    kill.assert_called_once_with(123, signal.SIGTERM)


def test_refuse_foreign_pid(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_LOG_DIR", str(tmp_path))
    (tmp_path / "api.pid").write_text(str(os.getpid()))
    monkeypatch.setattr(ctl, "send_stop", stop := Mock())
    assert ctl.control("stop", "api") == 1
    stop.assert_not_called()


def test_cleanup_secret(monkeypatch, capsys):
    secret = "redis://:secret@localhost"
    monkeypatch.setenv("PALLAS_REDIS_URL", secret)
    monkeypatch.setenv("REDIS_URL", "other")
    monkeypatch.setattr(ctl.redis.Redis, "from_url", connect := Mock(side_effect=ValueError(secret)))
    assert ctl.control("purge-stale", "all") == 1
    assert connect.call_args.args[0] == secret
    assert "secret" not in str(capsys.readouterr())


def test_summary_only_current_run(tmp_path):
    log = tmp_path / "log"
    log.write_bytes(b"startup summary: old\n")
    offset = log.stat().st_size
    assert not ctl.has_summary(log, offset)
    with log.open("ab") as stream:
        stream.write(b"startup summary: new")
    assert ctl.has_summary(log, offset)


def test_restart_clean_order(monkeypatch):
    actions = []
    monkeypatch.setattr(ctl, "operate", lambda action, name: actions.append((action, name)) is None)
    monkeypatch.setattr(ctl, "purge_stale", lambda: actions.append("purge") is None)
    assert ctl.control("restart-clean") == 0
    assert actions == [
        ("stop", "fast"),
        ("stop", "media"),
        ("stop", "api"),
        "purge",
        ("start", "api"),
        ("start", "media"),
        ("start", "fast"),
    ]


def test_scan_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(ctl, "ROOT", tmp_path)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("PALLAS_REDIS_URL", raising=False)
    (tmp_path / ".env").write_text("REDIS_URL='redis://localhost:1/3'")
    client = Mock()
    client.scan.side_effect = [(8, []), (0, [b"celery-task-meta-a"])]
    client.delete.return_value = 1
    connection = Mock()
    connection.__enter__ = Mock(return_value=client)
    connection.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(ctl.redis.Redis, "from_url", connect := Mock(return_value=connection))
    assert ctl.purge_stale()
    assert connect.call_args.args[0] == "redis://localhost:1/3"
    assert client.scan.call_args_list == [call(cursor, match="celery-task-meta-*", count=200) for cursor in (0, 8)]
    assert client.delete.call_args_list == [call(b"celery-task-meta-a"), call("unacked"), call("unacked_index")]


def test_worker_pid_fallback_without_info_logs(monkeypatch, tmp_path):
    child = Mock()
    child.poll.return_value = None
    monkeypatch.setattr(ctl, "launch", Mock(return_value=child))
    monkeypatch.setattr(ctl, "service_process", Mock(side_effect=[None] + [Mock(pid=123)] * 6))
    monkeypatch.setattr(ctl, "has_summary", Mock(return_value=False))
    now = [0]
    monkeypatch.setattr(ctl.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ctl.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    assert ctl.start_one("fast", tmp_path / "fast.pid")
    assert now[0] < 2


@pytest.mark.parametrize("name", ["api", "media", "fast"])
@pytest.mark.parametrize("running", [True, False])
def test_start_rechecks_pid_at_deadline(monkeypatch, tmp_path, name, running):
    child = Mock()
    child.poll.side_effect = [None, None, None if running else 1]
    monkeypatch.setattr(ctl, "launch", Mock(return_value=child))
    proc = Mock(pid=123)
    monkeypatch.setattr(ctl, "service_process", Mock(side_effect=[None, proc, proc]))
    monkeypatch.setattr(ctl, "has_summary", Mock(return_value=False))
    monkeypatch.setenv("PALLAS_START_WAIT_API_SEC", "1")
    monkeypatch.setenv("PALLAS_START_WAIT_SEC", "90")
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0.25, 1.25] if name == "api" else [0, 0, 0.25, 0.26, 1.25]
    monkeypatch.setattr(ctl, "time", clock)
    assert ctl.start_one(name, tmp_path / f"{name}.pid") == running
