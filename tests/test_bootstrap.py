import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import bootstrap
from app import bootstrap_runtime as runtime

CONFIG = """PALLAS_AI_API_TOKEN=bearer-secret
CALLBACK_HOST=localhost
CALLBACK_PORT=8088
CELERY_TASK_PACKAGES=all
REDIS_URL=redis://:redis-secret@localhost:1/0
"""


@pytest.fixture
def project(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bootstrap, "ROOT", tmp_path)
    monkeypatch.setattr("app.runtime_ctl.ROOT", tmp_path)
    for key in (
        "REDIS_URL",
        "PALLAS_REDIS_URL",
        "PALLAS_AI_API_TOKEN",
        "API_BEARER_TOKEN",
        "CALLBACK_HOST",
        "CALLBACK_PORT",
        "CELERY_TASK_PACKAGES",
        "PALLAS_BOT_HOST",
        "PALLAS_BOT_PORT",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(CONFIG)
    return path


@pytest.mark.parametrize("override", [None, "CALLBACK_HOST", "REDIS_URL", "API_BEARER_TOKEN", "CELERY_TASK_PACKAGES"])
def test_managed(project, monkeypatch, capsys, override):
    if override:
        monkeypatch.setenv(override, "wrong")
    monkeypatch.setattr(runtime, "ping", ping := Mock(return_value=True))
    monkeypatch.setattr(runtime, "docker_redis", docker := Mock())
    monkeypatch.setattr(runtime, "control", start := Mock())
    args = bootstrap.parse_args(["--managed-config-prepared", "--no-start"])
    assert runtime.prepare(args) == int(bool(override))
    assert ping.call_count == int(not override)
    assert project.read_text() == CONFIG
    docker.assert_not_called()
    start.assert_not_called()
    assert "secret" not in str(capsys.readouterr())


def test_sync(project, monkeypatch):
    monkeypatch.setenv("PALLAS_GPU", "1")
    monkeypatch.setattr(bootstrap.shutil, "which", lambda name: name)
    monkeypatch.setattr(bootstrap.subprocess, "run", run := Mock(return_value=Mock(returncode=0)))
    assert bootstrap.main(["--managed-config-prepared", "--no-start"]) == 0
    assert run.call_args_list[0].args[0] == ["uv", "sync", "--locked", "--all-groups", "--extra", "gpu"]
    assert project.read_text() == CONFIG
    assert len(run.call_args_list) == 2


@pytest.mark.parametrize("managed", [False, True])
def test_no_provision(project, monkeypatch, managed):
    monkeypatch.setenv("PALLAS_SKIP_REDIS", "0" if managed else "1")
    monkeypatch.setattr(runtime, "ping", Mock(return_value=False))
    monkeypatch.setattr(runtime, "docker_redis", docker := Mock())
    args = bootstrap.parse_args(["--no-start"] + (["--managed-config-prepared"] if managed else ["--bot-port", "8888"]))
    assert runtime.prepare(args) == int(managed)
    docker.assert_not_called()
    assert ("CALLBACK_PORT=8888" in project.read_text()) != managed


def test_validation_error_is_private(project):
    result = subprocess.run(
        [sys.executable, "-m", "app.bootstrap_runtime", "--managed-config-prepared", "--no-start"],
        env={**os.environ, "PYTHONPATH": str(Path(bootstrap.__file__).parents[1]), "CALLBACK_PORT": "bearer-secret"},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert b"secret" not in result.stdout + result.stderr
    assert b"Traceback" not in result.stderr


def test_check_only(project, monkeypatch):
    project.unlink()
    monkeypatch.setattr(runtime, "ping", Mock(return_value=False))
    monkeypatch.setattr(runtime, "docker_redis", docker := Mock())
    monkeypatch.setattr(runtime, "health_check", health := Mock())
    monkeypatch.setattr(runtime, "control", start := Mock())
    assert runtime.prepare(bootstrap.parse_args(["--check-only"])) == 0
    assert not project.exists()
    docker.assert_not_called()
    start.assert_not_called()
    health.assert_called_once()


@pytest.mark.parametrize("healthy", [True, False])
def test_managed_health(project, monkeypatch, healthy):
    monkeypatch.setenv("UVICORN_PORT", "9101")
    monkeypatch.setattr(runtime, "ping", Mock(return_value=True))
    monkeypatch.setattr(runtime, "health_check", health := Mock(return_value=healthy))
    monkeypatch.setattr(runtime, "control", start := Mock(return_value=0))
    assert runtime.prepare(bootstrap.parse_args(["--managed-config-prepared"])) == int(not healthy)
    start.assert_called_once_with("start", "all")
    health.assert_called_once_with("9101", after_start=True)
    assert project.read_text() == CONFIG


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("outcome", ["ok", "missing", "failed", "oserror"])
def test_install_submodules(project, monkeypatch, capsys, managed, outcome):
    (project.parent / ".git").touch()
    monkeypatch.setattr(bootstrap.shutil, "which", lambda name: None if outcome == "missing" else name)
    update = OSError("secret") if outcome == "oserror" else outcome == "ok"
    monkeypatch.setattr(bootstrap, "run_quiet", run := Mock(side_effect=[True, update]))
    assert bootstrap.install(managed) == (not managed or outcome == "ok")
    if outcome == "missing":
        assert run.call_count == 1
    else:
        assert run.call_args.args[0] == ["git", "submodule", "update", "--init", "--recursive"]
    stderr = capsys.readouterr().err
    assert ("子模块" in stderr) == (outcome != "ok")
    assert "secret" not in stderr
    assert project.read_text() == CONFIG


@pytest.mark.parametrize("recover", [True, False])
def test_health_retry_after_start(project, monkeypatch, capsys, recover):
    monkeypatch.setattr(runtime, "ping", Mock(return_value=True))
    monkeypatch.setattr(runtime, "control", Mock(return_value=0))
    clock = Mock()
    clock.monotonic.return_value = 0

    def advance(seconds):
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(bootstrap, "time", clock)
    connection = Mock()
    connection.request.side_effect = [ConnectionRefusedError(), None] if recover else ConnectionRefusedError()
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = b"{}"
    monkeypatch.setattr(bootstrap, "HTTPConnection", Mock(return_value=connection))
    assert runtime.prepare(bootstrap.parse_args(["--managed-config-prepared"])) == int(not recover)
    assert clock.monotonic.return_value == (0.5 if recover else 3)
    assert connection.close.call_count == (2 if recover else 6)
    assert capsys.readouterr().err.count("健康检查失败") == int(not recover)
