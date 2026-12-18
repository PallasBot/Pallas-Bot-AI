from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.http.factory import create_app
from app.media.services import service_logs
from app.media.services.service_logs import resolve_service_log_path, tail_log_lines


@pytest.fixture
def client() -> TestClient:
    return TestClient(
        create_app(enabled_endpoints={"ops_logs"}),
        headers={"Authorization": "Bearer test-api-token"},
    )


def test_resolve_service_log_path_prefers_uvicorn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "app.log").write_text("app\n", encoding="utf-8")
    (logs / "uvicorn.log").write_text("uvicorn\n", encoding="utf-8")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(logs))
    picked = resolve_service_log_path("uvicorn")
    assert picked is not None
    assert picked.name == "uvicorn.log"


def test_api_log_selection_prefers_actual_native_launcher_and_rechecks_empty_alias(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    monkeypatch.setattr(service_logs.settings, "log_path", str(root))
    native, legacy = root / "api.log", root / "uvicorn.log"
    legacy.write_text("", encoding="utf-8")
    native.write_text("", encoding="utf-8")
    (root / "app.log").write_text("shared worker noise\n", encoding="utf-8")

    def read():
        return client.get("/v1/ops/logs", params={"kind": "uvicorn"}).json()

    assert read()["path"] == str(native)
    assert read()["lines"] == []
    native.write_text("actual API startup\n", encoding="utf-8")
    assert read()["lines"] == ["actual API startup"]
    assert resolve_service_log_path("uvicorn") == native
    legacy.write_text("old container\n", encoding="utf-8")
    assert read()["lines"] == ["actual API startup"]
    native.write_text("", encoding="utf-8")
    assert read()["lines"] == ["old container"]
    assert resolve_service_log_path("uvicorn") == legacy
    monkeypatch.setattr(service_logs, "LEGACY_DOCKER_LOG_DIR", root)
    native.write_text("old native\n", encoding="utf-8")
    assert read()["lines"] == ["old container"]


def test_tail_log_lines_reads_recent(tmp_path: Path) -> None:
    path = tmp_path / "big.log"
    path.write_text("line-1\nline-2\nline-3\n", encoding="utf-8")
    assert tail_log_lines(path, 2) == ["line-2", "line-3"]


def test_ops_logs_endpoint_returns_tail(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "celery.log").write_text("a\nb\nc\n", encoding="utf-8")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(logs))

    resp = client.get("/api/ops/logs", params={"kind": "celery", "n": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["lines"] == ["b", "c"]
    assert body["error"] is None
    assert body["source"] == "ai"
    (logs / "celery-fast.log").write_text("play\n", encoding="utf-8")
    fast = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert fast.status_code == 200
    assert fast.json()["lines"] == ["play"]


def test_ops_logs_endpoint_missing_file(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(logs))

    resp = client.get("/api/ops/logs", params={"kind": "uvicorn"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["lines"] == []
    assert body["error"] == "日志文件不存在"
    assert body["code"] == "log_missing"


def test_ops_logs_requires_bearer_when_token_configured(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "uvicorn.log").write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(logs))
    monkeypatch.setattr("app.http.deps.api_auth.settings.api_bearer_token", "secret-token")

    denied = client.get("/api/ops/logs", params={"kind": "uvicorn"})
    assert denied.status_code == 401

    ok = client.get(
        "/api/ops/logs",
        params={"kind": "uvicorn"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert ok.status_code == 200
    assert ok.json()["lines"] == ["ok"]


def test_source_layout_separates_all_queue_logs(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(root))
    for filename, marker in {
        "api.log": "API",
        "celery.log": "LEGACY",
        "celery-media.log": "MEDIA",
        "celery-fast.log": "FAST",
    }.items():
        (root / filename).write_text(marker + "\n", encoding="utf-8")
    for kind, marker in {"uvicorn": "API", "celery": "LEGACY", "celery-media": "MEDIA", "celery-fast": "FAST"}.items():
        for prefix in ("/api", "/v1"):
            response = client.get(prefix + "/ops/logs", params={"kind": kind})
            assert response.status_code == 200
            assert response.json()["lines"] == [marker]
    assert client.get("/api/ops/logs", params={"kind": "../../secret"}).status_code == 422
    (root / "celery-fast.log").unlink()
    assert client.get("/api/ops/logs", params={"kind": "celery-fast"}).json()["error"]


def test_split_volume_uses_only_worker_directory(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "server" / "logs"
    for name in ("api", "media", "fast"):
        (root / name).mkdir(parents=True)
        (root / name / "app.log").write_text(name + "\n", encoding="utf-8")
    monkeypatch.setattr("app.media.services.service_logs.SPLIT_API_LOG_DIR", root / "api")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(root / "api"))
    (root / "api" / "celery-fast.log").write_text("stale\n", encoding="utf-8")
    (root / "api" / "uvicorn.log").write_text("stale API\n", encoding="utf-8")
    for kind, marker in {"uvicorn": "api", "celery-media": "media", "celery-fast": "fast"}.items():
        response = client.get("/api/ops/logs", params={"kind": kind})
        assert response.status_code == 200
        assert response.json()["lines"] == [marker]
    (root / "fast" / "app.log").unlink()
    missing = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert missing.json()["lines"] == []
    assert missing.json()["error"]


def test_ordinary_api_directory_cannot_read_sibling_worker(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("api", "fast"):
        (tmp_path / name).mkdir()
    (tmp_path / "fast" / "app.log").write_text("not this service\n", encoding="utf-8")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(tmp_path / "api"))
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert response.json()["lines"] == []
    assert response.json()["error"]


def test_rejects_symlink_and_swapped_log_directory(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "celery-fast.log").write_text("secret-marker\n", encoding="utf-8")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(root))
    try:
        (root / "celery-fast.log").symlink_to(outside / "celery-fast.log")
    except OSError:
        pytest.skip("system does not permit symbolic links")
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert response.json()["lines"] == []
    assert response.json()["code"] == "path_denied"
    assert "secret-marker" not in response.text
    (root / "celery-fast.log").unlink()
    root.rmdir()
    root.symlink_to(outside, target_is_directory=True)
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert response.json()["lines"] == []
    assert response.json()["code"] == "path_denied"
    assert str(outside) not in response.text


def test_split_worker_directory_cannot_escape_volume(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "server" / "logs"
    (root / "api").mkdir(parents=True)
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "app.log").write_text("secret-marker\n", encoding="utf-8")
    try:
        (root / "fast").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("system does not permit symbolic links")
    monkeypatch.setattr("app.media.services.service_logs.SPLIT_API_LOG_DIR", root / "api")
    monkeypatch.setattr("app.media.services.service_logs.settings.log_path", str(root / "api"))
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert response.json()["lines"] == []
    assert response.json()["code"] == "path_denied"
    assert str(outside) not in response.text


def test_rejects_directory_replacement_between_stat_and_open(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not service_logs._DIR_FD_SUPPORTED:
        pytest.skip("directory descriptors unavailable")
    root = tmp_path / "logs"
    root.mkdir()
    (root / "celery-fast.log").write_text("old log\n", encoding="utf-8")
    monkeypatch.setattr(service_logs.settings, "log_path", str(root))
    original_open = os.open
    swapped = False

    def swap_directory(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "celery-fast.log" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            root.rename(tmp_path / "old")
            root.mkdir()
            (root / "celery-fast.log").write_text("not the opened directory\n", encoding="utf-8")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(service_logs.os, "open", swap_directory)
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert swapped
    assert response.json()["lines"] == []
    assert response.json()["code"] == "path_denied"


def test_rejects_file_replacement_between_stat_and_open(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not service_logs._DIR_FD_SUPPORTED:
        pytest.skip("directory descriptors unavailable")
    root = tmp_path / "logs"
    root.mkdir()
    (root / "celery-fast.log").write_text("old log\n", encoding="utf-8")
    monkeypatch.setattr(service_logs.settings, "log_path", str(root))
    original_open = os.open
    swapped = False

    def swap_file(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "celery-fast.log" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            (root / "celery-fast.log").rename(root / "rotated.log")
            (root / "celery-fast.log").write_text("new file\n", encoding="utf-8")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(service_logs.os, "open", swap_file)
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert swapped
    assert response.json()["lines"] == []
    assert response.json()["code"] == "path_denied"


def test_no_dir_fd_fallback_rejects_symlink_roots(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_logs, "_DIR_FD_SUPPORTED", False)
    safe = tmp_path / "safe"
    safe.mkdir()
    (safe / "api.log").write_text("safe\n", encoding="utf-8")
    monkeypatch.setattr(service_logs.settings, "log_path", str(safe))
    assert client.get("/api/ops/logs", params={"kind": "uvicorn"}).json()["lines"] == ["safe"]
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(safe, target_is_directory=True)
    except OSError:
        pytest.skip("system does not permit symbolic links")
    monkeypatch.setattr(service_logs.settings, "log_path", str(linked))
    response = client.get("/api/ops/logs", params={"kind": "uvicorn"})
    assert response.json()["lines"] == []
    assert response.json()["code"] == "path_denied"


def test_unreadable_log_error_does_not_expose_exception(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_logs.settings, "log_path", str(tmp_path))
    (tmp_path / "celery-fast.log").write_text("private\n", encoding="utf-8")

    def deny(_path):
        raise PermissionError(errno.EACCES, "secret traceback text")

    monkeypatch.setattr(service_logs, "_open_log_file", deny)
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert response.status_code == 200
    assert response.json()["lines"] == []
    assert response.json()["code"] == "log_unreadable"
    assert response.json()["error"] == "日志文件不可读取"
    assert "secret traceback" not in response.text


def test_log_read_limits_bytes_even_when_file_grows(tmp_path: Path) -> None:
    path = tmp_path / "log"
    path.write_text("old\n" + "A" * 50 + "\nlast\n", encoding="utf-8")
    assert tail_log_lines(path, 20, max_tail_bytes=15) == ["last"]

    with path.open("rb") as fh:

        class GrowingFile:
            def fileno(self):
                return fh.fileno()

            def seek(self, offset):
                with path.open("ab") as writer:
                    writer.write(b"new\n" * 10)
                return fh.seek(offset)

            def read(self, size):
                assert size == 15
                return fh.read(size)

        assert service_logs._tail_open_file(GrowingFile(), 2000, 15) == ["last"]


def test_empty_missing_auth_and_limits_are_distinct(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_logs.settings, "log_path", str(tmp_path))
    (tmp_path / "api.log").touch()
    empty = client.get("/api/ops/logs", params={"kind": "uvicorn"})
    assert empty.json()["lines"] == []
    assert empty.json()["error"] is None
    assert "code" not in empty.json()
    assert client.get("/api/ops/logs", params={"n": 0}).status_code == 422
    assert client.get("/api/ops/logs", params={"n": 2001}).status_code == 422
    assert client.get("/api/ops/logs", headers={"Authorization": ""}).status_code == 401
    monkeypatch.setattr(service_logs.settings, "api_bearer_token", "")
    assert client.get("/api/ops/logs").status_code == 503


def test_non_regular_log_file_is_denied(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_logs.settings, "log_path", str(tmp_path))
    target = tmp_path / "celery-fast.log"
    if hasattr(os, "mkfifo"):
        os.mkfifo(target)
    else:
        target.mkdir()
    response = client.get("/api/ops/logs", params={"kind": "celery-fast"})
    assert response.status_code == 200
    assert response.json()["code"] == "path_denied"
    assert response.json()["lines"] == []
