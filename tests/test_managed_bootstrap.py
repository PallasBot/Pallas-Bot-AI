from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def bootstrap_fixture(tmp_path: Path):
    if not shutil.which("bash"):
        pytest.skip("bash not available")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(REPO_ROOT / "scripts/ai_bootstrap.sh", scripts)
    (scripts / "ctl.sh").write_text("#!/bin/bash\necho unexpected-ctl >> calls\nexit 9\n")
    (scripts / "ctl.sh").chmod(0o755)
    bin_path = tmp_path / "bin"
    bin_path.mkdir()
    # Fake install/tool invocation, but execute real Pydantic settings validation.
    uv = bin_path / "uv"
    uv.write_text(
        """#!/bin/bash
set -eu
case "$1" in
  --version) echo 'uv fixture';;
  sync) echo "$*" >> calls; mkdir -p .venv;;
  run)
    shift 3
    code=$(cat)
    if [[ "$code" == *"import redis"* ]]; then
      echo redis-check >> calls
      exit "${TEST_REDIS_EXIT:-0}"
    fi
    printf '%s' "$code" | "$TEST_PYTHON" "$@"
    ;;
  *) exit 7;;
esac
"""
    )
    uv.chmod(0o755)
    for name in ("docker", "redis-cli", "curl"):
        script = bin_path / name
        script.write_text(f"#!/bin/bash\necho unexpected-{name} >> calls\nexit 4\n")
        script.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(bin_path) + os.pathsep + os.environ["PATH"],
        "TEST_PYTHON": sys.executable,
        "PYTHONPATH": str(REPO_ROOT),
    }
    for key in (
        "PALLAS_AI_API_TOKEN",
        "API_BEARER_TOKEN",
        "CALLBACK_HOST",
        "CALLBACK_PORT",
        "REDIS_URL",
        "CELERY_TASK_PACKAGES",
    ):
        env.pop(key, None)
    dotenv = "\n".join([
        "PALLAS_AI_API_TOKEN=fixture-secret-abc123",
        "CALLBACK_HOST=bot.internal",
        "CALLBACK_PORT=8088",
        "CELERY_TASK_PACKAGES=all",
        "REDIS_URL=redis://user:fixture-redis-password@127.0.0.1:9999/0",
        "",
    ])
    (tmp_path / ".env").write_text(dotenv)
    return tmp_path, env, dotenv


def _run(root: Path, env: dict, *args):
    return subprocess.run(
        ["bash", str(root / "scripts/ai_bootstrap.sh"), *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _assert_no_secret_and_no_side_effect(result, root, dotenv):
    assert "fixture-secret-abc123" not in result.stdout + result.stderr
    assert "fixture-redis-password" not in result.stdout + result.stderr
    assert (root / ".env").read_text() == dotenv
    assert "unexpected-docker" not in (root / "calls").read_text()
    assert "unexpected-ctl" not in (root / "calls").read_text()


def test_managed_prepared_does_not_write_or_start(bootstrap_fixture):
    root, env, dotenv = bootstrap_fixture
    result = _run(
        root, env, "--managed-config-prepared", "--no-start", "--bot-host", "bot.internal", "--bot-port", "8088"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_no_secret_and_no_side_effect(result, root, dotenv)
    assert "sync --locked" in (root / "calls").read_text()
    assert "redis-check" in (root / "calls").read_text()
    assert "unexpected-curl" not in (root / "calls").read_text()


def test_managed_prepared_effective_override_fails_closed(bootstrap_fixture):
    root, env, dotenv = bootstrap_fixture
    env.update(CALLBACK_HOST="other-host", PYTHONOPTIMIZE="1")
    result = _run(root, env, "--managed-config-prepared", "--no-start", "--bot-host", "bot.internal")
    assert result.returncode != 0
    _assert_no_secret_and_no_side_effect(result, root, dotenv)
    assert "redis-check" not in (root / "calls").read_text()


def test_managed_prepared_unreachable_redis_fails_without_docker(bootstrap_fixture):
    root, env, dotenv = bootstrap_fixture
    env["TEST_REDIS_EXIT"] = "1"
    result = _run(root, env, "--managed-config-prepared", "--no-start", "--bot-host", "bot.internal")
    assert result.returncode != 0
    _assert_no_secret_and_no_side_effect(result, root, dotenv)
    assert "redis-check" in (root / "calls").read_text()


def test_check_only_does_not_create_dotenv(bootstrap_fixture):
    root, env, _ = bootstrap_fixture
    (root / ".env").unlink()
    result = _run(root, env, "--check-only")
    assert result.returncode == 0
    assert not (root / ".env").exists()
    assert "unexpected-docker" not in (root / "calls").read_text()
    assert "sync " not in (root / "calls").read_text()
