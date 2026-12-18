from __future__ import annotations

import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.http.factory import create_app
from app.http.routers import MEDIA_CORE_ENDPOINTS, resolve_enabled_endpoints
from app.media import assets
from app.media.assets import (
    REPO_ROOT,
    collect_asset_status,
    delete_assets,
    download_and_extract_missing,
    get_download_job,
    heal_extracted_markers,
    parse_models_txt,
    start_download_job,
)


@pytest.fixture(autouse=True)
def local_asset_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = assets._manifest()
    for entry in manifest["assets"].values():
        entry.update(download_bytes=None, sha256=None, revision=None)
    monkeypatch.setattr(assets, "_manifest", lambda: manifest)


def test_repo_root_is_ai_repository() -> None:
    assert (REPO_ROOT / "pyproject.toml").is_file()
    assert (REPO_ROOT / "resource").is_dir()
    assert REPO_ROOT.name != "app"


def test_parse_models_txt(tmp_path: Path) -> None:
    p = tmp_path / "models.txt"
    p.write_text(
        "https://example.com/a.zip\n  out=resource/chat/models/models.zip\n",
        encoding="utf-8",
    )
    mapping = parse_models_txt(p)
    assert mapping["resource/chat/models/models.zip"] == "https://example.com/a.zip"


def test_collect_asset_status_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    monkeypatch.setattr(
        "app.media.assets.celery_task_package_enabled",
        lambda alias: alias == "llm",
    )
    (tmp_path / "resource").mkdir()
    st = collect_asset_status(tmp_path)
    assert st.deploy_mode == "source"
    assert st.download_allowed is True
    assert st.all_media_assets_ready is False
    assert "missing_chat" in st.hints
    assert st.media_packages_enabled["sing"] is False


def test_collect_asset_status_rejects_stale_markers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    monkeypatch.setattr("app.media.assets.celery_task_package_enabled", lambda alias: True)
    for _aid, marker, _zip in (
        ("chat", "resource/chat/models/.extracted", ""),
        ("sing_pallas", "resource/sing/models/pallas/.extracted", ""),
        ("sing_pretrain", "resource/sing/models/pretrain/.extracted", ""),
        ("tts", "resource/tts/.extracted", ""),
    ):
        path = tmp_path / marker
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    st = collect_asset_status(tmp_path)
    assert st.all_media_assets_ready is False


def test_heal_markers_from_legacy_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """老用户：权重已落地但无 .extracted 时，状态应就绪并自动补标记。"""
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    monkeypatch.setattr("app.media.assets.celery_task_package_enabled", lambda alias: True)

    chat = tmp_path / "resource/chat/models"
    chat.mkdir(parents=True)
    (chat / "rwkv7-g1f-1.5b.pth").write_bytes(b"x")
    (chat / "rwkv_vocab_v20230424.txt").write_text("v", encoding="utf-8")

    pallas = tmp_path / "resource/sing/models/pallas"
    pallas.mkdir(parents=True)
    (pallas / "pallas.pt").write_bytes(b"x")

    pretrain = tmp_path / "resource/sing/models/pretrain"
    (pretrain / "contentvec").mkdir(parents=True)
    (pretrain / "rmvpe").mkdir(parents=True)
    (pretrain / "contentvec/checkpoint_best_legacy_500.pt").write_bytes(b"x")
    (pretrain / "rmvpe/model.pt").write_bytes(b"x")

    tts_pm = tmp_path / "resource/tts/pretrained_models"
    tts_pm.mkdir(parents=True)
    (tts_pm / "chinese-hubert-base").mkdir()
    (tts_pm / "chinese-hubert-base/config.json").write_text("{}", encoding="utf-8")
    (tts_pm / "chinese-hubert-base/pytorch_model.bin").write_bytes(b"x")

    assert not (tmp_path / "resource/chat/models/.extracted").is_file()
    st = collect_asset_status(tmp_path)
    assert st.all_media_assets_ready is True
    assert not (tmp_path / "resource/chat/models/.extracted").is_file()
    assert sorted(heal_extracted_markers(root=tmp_path)) == ["chat", "sing_pallas", "sing_pretrain", "tts"]
    assert (tmp_path / "resource/chat/models/.extracted").is_file()
    assert (tmp_path / "resource/sing/models/pallas/.extracted").is_file()
    assert (tmp_path / "resource/sing/models/pretrain/.extracted").is_file()
    assert (tmp_path / "resource/tts/.extracted").is_file()


def test_download_and_extract_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")

    def fake_retrieve(url: str, filename: str | Path, reporthook=None, **kwargs) -> tuple[str, None]:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as zf:
            if str(filename).endswith("chat.part"):
                zf.writestr("model.pth", "ok")
                zf.writestr("rwkv_vocab_v20230424.txt", "ok")
            elif str(filename).endswith("sing_pallas.part"):
                zf.writestr("pallas.pt", "ok")
            elif str(filename).endswith("sing_pretrain.part"):
                zf.writestr("contentvec/model.pt", "ok")
                zf.writestr("rmvpe/model.pt", "ok")
            else:
                zf.writestr("pretrained_models/s1v3.ckpt", "ok")
        if reporthook is not None:
            reporthook(1, 4, 4)
        return str(path), None

    monkeypatch.setattr("app.media.assets.urlretrieve", fake_retrieve)
    progress: list[str] = []
    download_and_extract_missing(root=tmp_path, progress=progress)
    assert (tmp_path / "resource/chat/models/.extracted").is_file()
    assert (tmp_path / "resource/tts/.extracted").is_file()
    assert any("download chat" in line for line in progress)


def test_start_download_job_docker_forbidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "docker")
    (tmp_path / "resource").mkdir()
    with pytest.raises(PermissionError):
        start_download_job(root=tmp_path)


def test_api_media_assets_status() -> None:
    client = TestClient(
        create_app(enabled_endpoints={"media_assets"}),
        headers={"Authorization": "Bearer test-api-token"},
    )
    resp = client.get("/api/media/assets/status")
    assert resp.status_code == 200
    body = resp.json()
    assert "deploy_mode" in body
    assert "assets" in body
    assert "chat" in body["assets"]


def test_api_media_assets_download_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "docker")
    client = TestClient(
        create_app(enabled_endpoints={"media_assets"}),
        headers={"Authorization": "Bearer test-api-token"},
    )
    resp = client.post("/api/media/assets/download")
    assert resp.status_code == 409


def test_delete_assets_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    monkeypatch.setattr("app.media.assets.celery_task_package_enabled", lambda alias: True)
    marker = tmp_path / "resource/tts/.extracted"
    marker.parent.mkdir(parents=True)
    marker.touch()
    (tmp_path / "resource/tts/pretrained_models").mkdir(parents=True)
    (tmp_path / "resource/tts/pretrained_models/s1v3.ckpt").write_bytes(b"x")
    result = delete_assets(assets=["tts"], root=tmp_path)
    assert "tts" in result["deleted"]
    assert result["status"]["assets"]["tts"]["ready"] is False


def test_start_download_job_selective(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    monkeypatch.setattr("app.media.assets.celery_task_package_enabled", lambda alias: True)

    def fake_retrieve(url: str, filename: str | Path, reporthook=None, **kwargs) -> tuple[str, None]:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as zf:
            if str(filename).endswith("chat.part"):
                zf.writestr("model.pth", "ok")
                zf.writestr("rwkv_vocab_v20230424.txt", "ok")
            elif str(filename).endswith("sing_pallas.part"):
                zf.writestr("pallas.pt", "ok")
            elif str(filename).endswith("sing_pretrain.part"):
                zf.writestr("contentvec/model.pt", "ok")
                zf.writestr("rmvpe/model.pt", "ok")
            else:
                zf.writestr("pretrained_models/s1v3.ckpt", "ok")
        if reporthook is not None:
            reporthook(1, 4, 4)
        return str(path), None

    monkeypatch.setattr("app.media.assets.urlretrieve", fake_retrieve)
    (tmp_path / "resource").mkdir()
    job = start_download_job(root=tmp_path, assets=["tts"])
    assert job["state"] in {"running", "done"}
    assert "tts" in job.get("assets", [])
    assert int(job.get("progress_percent") or 0) >= 0


def test_start_download_job_progress_reaches_100(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    monkeypatch.setattr("app.media.assets.celery_task_package_enabled", lambda alias: True)

    def fake_retrieve(url: str, filename: str | Path, reporthook=None, **kwargs) -> tuple[str, None]:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as zf:
            if str(filename).endswith("chat.part"):
                zf.writestr("model.pth", "ok")
                zf.writestr("rwkv_vocab_v20230424.txt", "ok")
            elif str(filename).endswith("sing_pallas.part"):
                zf.writestr("pallas.pt", "ok")
            elif str(filename).endswith("sing_pretrain.part"):
                zf.writestr("contentvec/model.pt", "ok")
                zf.writestr("rmvpe/model.pt", "ok")
            else:
                zf.writestr("pretrained_models/s1v3.ckpt", "ok")
        if reporthook is not None:
            reporthook(1, 8, 8)
        return str(path), None

    monkeypatch.setattr("app.media.assets.urlretrieve", fake_retrieve)
    (tmp_path / "resource").mkdir()
    job = start_download_job(root=tmp_path, assets=["tts"])
    job_id = str(job["job_id"])
    final = None
    for _ in range(80):
        time.sleep(0.05)
        final = get_download_job(job_id, tmp_path)
        if final and final.get("state") in {"done", "failed"}:
            break
    assert final is not None
    assert final["state"] == "done"
    assert int(final.get("progress_percent") or 0) == 100
    assert any("ready tts" in line for line in (final.get("lines") or []))


def test_media_assets_in_media_core() -> None:
    assert "media_assets" in MEDIA_CORE_ENDPOINTS
    assert "media_models" in MEDIA_CORE_ENDPOINTS
    assert "media_assets" in resolve_enabled_endpoints({"media_assets", "media_tasks"})


def _fixture_archive(root: Path) -> Path:
    archive = root / "fixture.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("pretrained_models/s1v3.ckpt", "new-model")
    return archive


def _write_fixture_manifest(root: Path, archive: Path) -> None:
    import hashlib  # noqa: PLC0415
    import json  # noqa: PLC0415

    manifest = assets._manifest()
    manifest["assets"]["tts"].update(
        sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        download_bytes=archive.stat().st_size,
        revision="fixture-revision",
    )
    (root / "resource").mkdir(exist_ok=True)
    (root / "resource/media-assets-manifest.json").write_text(json.dumps(manifest))


def _process_script(root: Path, *, crash: bool = False) -> list[str]:
    import sys  # noqa: PLC0415

    code = r"""
import os, shutil, sys, time, json
from pathlib import Path
from app.media import assets
root = Path(sys.argv[1])
assets.REPO_ROOT = root
assets._manifest = lambda: json.loads((root / "resource/media-assets-manifest.json").read_text())
os.environ["AI_DEPLOY_MODE"] = "source"
def retrieve(url, target, reporthook=None, **kwargs):
    with (root / "downloads.txt").open("a") as log:
        log.write("download\n")
    shutil.copy2(root / "fixture.zip", target)
    (root / "download_started").touch()
    while not (root / "allow_download").exists():
        time.sleep(.02)
    return str(target), None
assets.urlretrieve = retrieve
if sys.argv[2] == "crash":
    assets._extract_zip = lambda *a, **kw: os._exit(19)
job = assets.start_download_job(root=root, assets=["tts"], automatic=True)
(root / "first-job").write_text(job["job_id"])
while True:
    status = assets.get_download_job(job["job_id"], root)
    if status["state"] != "running":
        break
    time.sleep(.04)
"""
    return [sys.executable, "-c", code, str(root), "crash" if crash else "normal"]


def _wait_for_file(path: Path) -> None:
    for _ in range(300):
        if path.is_file():
            return
        time.sleep(0.02)
    pytest.fail(f"missing fixture signal {path.name}")


def test_crossprocess_job_reuse_and_delete_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    archive = _fixture_archive(tmp_path)
    _write_fixture_manifest(tmp_path, archive)
    manifest = json.loads((tmp_path / "resource/media-assets-manifest.json").read_text())
    monkeypatch.setattr(assets, "_manifest", lambda: manifest)
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    proc = subprocess.Popen(_process_script(tmp_path))  # noqa: S603
    try:
        _wait_for_file(tmp_path / "first-job")
        _wait_for_file(tmp_path / "download_started")
        duplicate = start_download_job(root=tmp_path, assets=["tts"], automatic=True)
        assert duplicate["job_id"] == (tmp_path / "first-job").read_text()
        with pytest.raises(PermissionError, match="asset_busy"):
            delete_assets(root=tmp_path, assets=["tts"])
        (tmp_path / "allow_download").touch()
        assert proc.wait(timeout=10) == 0
        assert get_download_job(duplicate["job_id"], tmp_path)["state"] == "done"
        assert (tmp_path / "downloads.txt").read_text().splitlines() == ["download"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_process_exit_resumes_validated_archive_without_redownload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    archive = _fixture_archive(tmp_path)
    _write_fixture_manifest(tmp_path, archive)
    manifest = json.loads((tmp_path / "resource/media-assets-manifest.json").read_text())
    monkeypatch.setattr(assets, "_manifest", lambda: manifest)
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    (tmp_path / "allow_download").touch()
    proc = subprocess.Popen(_process_script(tmp_path, crash=True))  # noqa: S603
    try:
        assert proc.wait(timeout=10) == 19
        job_id = (tmp_path / "first-job").read_text()
        with assets.asset_use(["tts"], root=tmp_path):
            with pytest.raises(assets.AssetBusyError):
                start_download_job(root=tmp_path, assets=["tts"])
            assert get_download_job(job_id, tmp_path)["error"] == "interrupted"
        monkeypatch.setattr(assets, "urlretrieve", lambda *a, **kw: pytest.fail("validated archive redownloaded"))
        download_and_extract_missing(root=tmp_path, asset_ids=["tts"])
        assert assets.asset_content_ready("tts", tmp_path)
        assert (tmp_path / "downloads.txt").read_text().splitlines() == ["download"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_asset_invalid_digest_preserves_existing_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil  # noqa: PLC0415

    archive = _fixture_archive(tmp_path)
    manifest = assets._manifest()
    manifest["assets"]["tts"].update(sha256="f" * 64, download_bytes=archive.stat().st_size, revision="bad")
    target = tmp_path / "resource/tts"
    target.mkdir(parents=True)
    old = target / "custom-config"
    old.write_bytes(b"old")
    monkeypatch.setattr(assets, "urlretrieve", lambda url, path, **kw: shutil.copy2(archive, path))
    with pytest.raises(ValueError, match="asset_archive_invalid"):
        download_and_extract_missing(root=tmp_path, asset_ids=["tts"])
    assert old.read_bytes() == b"old"
    assert not (target / ".extracted").exists()


def test_asset_archive_rejects_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil  # noqa: PLC0415

    archive = _fixture_archive(tmp_path)
    with zipfile.ZipFile(archive, "a") as zf:
        zf.writestr("../outside", "bad")
    monkeypatch.setattr(assets, "urlretrieve", lambda url, path, **kw: shutil.copy2(archive, path))
    with pytest.raises(ValueError, match="unsafe_archive"):
        download_and_extract_missing(root=tmp_path, asset_ids=["tts"])
    assert not (tmp_path / "resource/tts/.extracted").exists()


def test_asset_disk_full_before_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil  # noqa: PLC0415

    manifest = assets._manifest()
    manifest["assets"]["tts"]["download_bytes"] = 10
    monkeypatch.setattr(shutil, "disk_usage", lambda _: type("Disk", (), {"free": 9})())
    monkeypatch.setattr(assets, "urlretrieve", lambda *a, **kw: pytest.fail("download must not start"))
    with pytest.raises(OSError, match="insufficient_disk"):
        download_and_extract_missing(root=tmp_path, asset_ids=["tts"])


def test_asset_worker_lock_and_restart_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    (tmp_path / "resource").mkdir()
    with assets.asset_use(["tts"], root=tmp_path), pytest.raises(PermissionError, match="asset_busy"):
        delete_assets(root=tmp_path, assets=["tts"])
    delete_assets(root=tmp_path, assets=["tts"])
    with pytest.raises(PermissionError, match="asset_restart_required"), assets.asset_use(["tts"], root=tmp_path):
        pytest.fail("stale worker should never access changed assets")


def test_asset_delete_retains_dependencies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DEPLOY_MODE", "source")
    (tmp_path / "resource").mkdir()
    with pytest.raises(PermissionError, match="asset_required_by_capability"):
        delete_assets(root=tmp_path, assets=["sing_pretrain"], retain_capabilities=["sing"])


def test_activation_rename_failure_restores_previous_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil  # noqa: PLC0415

    archive = _fixture_archive(tmp_path)
    target = tmp_path / "resource/tts"
    target.mkdir(parents=True)
    (target / "custom-config").write_text("preserve")
    original_rename = Path.rename

    def fail_activation(self, destination):
        if Path(destination) == target and ".validation" in str(self.parent.parent.parent):
            raise OSError("injected activation failure")
        # Robustly simulate new candidate (backup restore path must still be allowed).
        if Path(destination) == target and "tts.validation" in self.parts:
            raise OSError("injected activation failure")
        return original_rename(self, destination)

    monkeypatch.setattr(Path, "rename", fail_activation)
    monkeypatch.setattr(assets, "urlretrieve", lambda url, path, **kw: shutil.copy2(archive, path))
    with pytest.raises(OSError, match="injected activation failure"):
        download_and_extract_missing(root=tmp_path, asset_ids=["tts"])
    assert (target / "custom-config").read_text() == "preserve"
    assert not (target / ".extracted").exists()
