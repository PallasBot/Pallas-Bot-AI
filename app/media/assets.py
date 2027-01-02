"""媒体权重（chat/sing/tts）就绪探测与源码侧下载 / 删除任务。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from collections.abc import Callable

from app.core.celery import celery_task_package_enabled
from app.core.logger import logger
from app.media.asset_archive import (
    ASSET_IDS,  # noqa: F401
    ASSET_SPECS,
    asset_content_ready,
    asset_size_bytes,
    extract_validated_zip,
    normalize_asset_ids,
    parse_models_txt,
)
from app.media.asset_archive import (
    DEFAULT_ASSET_URLS as _DEFAULT_URLS,
)
from app.media.asset_archive import (
    asset_progress_percent as _asset_progress_percent,
)
from app.media.asset_archive import (
    atomic_json as _atomic_json,
)
from app.media.asset_archive import (
    nonempty_file as _nonempty_file,  # noqa: F401
)
from app.media.asset_archive import (
    read_json as _read_json,
)
from app.media.asset_archive import (
    recover_backup as _recover_backup,
)
from app.media.asset_archive import (
    safe_rmtree as _safe_rmtree,
)
from app.media.asset_archive import (
    valid_archive as _valid_archive,
)
from app.media.asset_archive import (
    work_dir as _work_dir,
)
from app.media.asset_lock import AssetBusyError, asset_lock

# app/media/assets.py → 仓库根（勿用 parents[1]，那会落到 app/）
REPO_ROOT = Path(__file__).resolve().parents[2]

_worker_generations: dict[tuple[int, str, str], str | None] = {}


def _mark_asset_changed(base: Path, aid: str) -> None:
    _atomic_json(_work_dir(base) / f"{aid}.generation.json", {"generation": uuid.uuid4().hex})


@contextmanager
def asset_use(asset_ids: list[str], *, root: Path | None = None):
    """Keep mutation and model consumption mutually exclusive; cached pipelines need restart after changes."""
    base = repo_root(root)
    with ExitStack() as stack:
        for aid in sorted(set(asset_ids)):
            stack.enter_context(asset_lock(_work_dir(base), aid, shared=True))
            marker = next(marker for item, marker, _ in ASSET_SPECS if item == aid)
            if not (base / marker).parent.exists() and (_work_dir(base) / f"{aid}.backup").exists():
                raise AssetBusyError("asset_repair_required")
            generation = (_read_json(_work_dir(base) / f"{aid}.generation.json") or {}).get("generation")
            key = (os.getpid(), str(base), aid)
            if key in _worker_generations and _worker_generations[key] != generation:
                raise AssetBusyError("asset_restart_required")
            _worker_generations[key] = generation
        yield


def worker_asset_generations(capabilities: list[str]) -> dict[str, dict]:
    base = repo_root()
    deps = _manifest()["capabilities"]
    result = {}
    for cap in capabilities:
        changed = False
        for aid in deps.get(cap, []):
            live = (_read_json(_work_dir(base) / f"{aid}.generation.json") or {}).get("generation")
            key = (os.getpid(), str(base), aid)
            if key in _worker_generations and _worker_generations[key] != live:
                changed = True
        result[cap] = {"status": "failed", "reason": "asset_restart_required"} if changed else {"status": "passed"}
    return result


def _manifest() -> dict:
    return json.loads(Path(__file__).with_name("assets_manifest.json").read_text(encoding="utf-8"))


def _job_path(base: Path, job_id: str) -> Path:
    return _work_dir(base) / f"{job_id}.json"


def _publish_job(base: Path, payload: dict) -> None:
    _atomic_json(_job_path(base, payload["job_id"]), payload)


def _active_job(base: Path, aid: str) -> dict | None:
    owner = _read_json(_work_dir(base) / f"{aid}.owner.json")
    job = (owner or {}).get("job_id", "")
    if not isinstance(job, str) or len(job) != 32 or any(ch not in "0123456789abcdef" for ch in job):
        return None
    return get_download_job(job, base)


def manifest_status(root: Path | None = None, capabilities: list[str] | None = None) -> dict:
    base = repo_root(root)
    manifest = _manifest()
    selected = capabilities if capabilities is not None else list(manifest["capabilities"])
    if set(selected) - set(manifest["capabilities"]):
        raise ValueError("unknown_capability")
    required = sorted({asset for name in selected for asset in manifest["capabilities"][name]})
    status = collect_asset_status(base)
    assets = manifest["assets"]
    for aid, info in assets.items():
        info.update(
            ready=status.assets[aid]["ready"],
            actual_installed_bytes=status.assets[aid]["size_bytes"],
            automatic_download_allowed=bool(info.get("sha256") and info.get("download_bytes") and info.get("revision")),
        )
    return {
        **manifest,
        "selected_capabilities": selected,
        "required_assets": required,
        "deploy_mode": status.deploy_mode,
        "write_allowed": status.download_allowed,
        "safe_write": status.download_allowed
        and all(assets[aid]["ready"] or assets[aid]["automatic_download_allowed"] for aid in required),
        "asset_lock_version": 1,
        "free_disk_bytes": shutil.disk_usage(base / "resource").free if (base / "resource").is_dir() else None,
    }


@dataclass
class MediaAssetStatus:
    deploy_mode: str
    media_packages_enabled: dict[str, bool]
    assets: dict[str, dict[str, Any]]
    all_media_assets_ready: bool
    hints: list[str] = field(default_factory=list)
    download_allowed: bool = False
    delete_allowed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "deploy_mode": self.deploy_mode,
            "media_packages_enabled": self.media_packages_enabled,
            "assets": self.assets,
            "all_media_assets_ready": self.all_media_assets_ready,
            "hints": self.hints,
            "download_allowed": self.download_allowed,
            "delete_allowed": self.delete_allowed,
        }


def repo_root(root: Path | None = None) -> Path:
    return root if root is not None else REPO_ROOT


def detect_deploy_mode(root: Path | None = None) -> str:
    forced = (os.environ.get("AI_DEPLOY_MODE") or "").strip().lower()
    if forced in {"source", "docker", "unknown"}:
        return forced
    if Path("/.dockerenv").is_file() or (os.environ.get("PALLAS_AI_IN_DOCKER") or "").strip() == "1":
        return "docker"
    base = repo_root(root)
    resource = base / "resource"
    if not resource.is_dir() or not os.access(resource, os.W_OK):
        return "unknown"
    return "source"


def media_packages_enabled() -> dict[str, bool]:
    return {
        "sing": celery_task_package_enabled("sing"),
        "tts": celery_task_package_enabled("tts"),
        "chat": celery_task_package_enabled("chat"),
    }


def heal_extracted_markers(*, root: Path | None = None) -> list[str]:
    """内容已就绪但缺标记时补写 .extracted，避免升级后误报缺失或重复下载。"""
    base = repo_root(root)
    healed: list[str] = []
    for asset_id, marker_rel, _zip_rel in ASSET_SPECS:
        marker = base / marker_rel
        if marker.is_file():
            continue
        if not asset_content_ready(asset_id, base):
            continue
        try:
            with asset_lock(_work_dir(base), asset_id):
                if asset_content_ready(asset_id, base) and not marker.exists():
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()
                    healed.append(asset_id)
        except (AssetBusyError, OSError):
            continue
    return healed


def asset_is_ready(asset_id: str, marker_rel: str, base: Path) -> bool:
    del marker_rel
    return asset_content_ready(asset_id, base)


def collect_asset_status(root: Path | None = None) -> MediaAssetStatus:
    base = repo_root(root)
    mode = detect_deploy_mode(base)
    packages = media_packages_enabled()
    assets: dict[str, dict[str, Any]] = {}
    hints: list[str] = []
    all_ready = True
    for asset_id, marker_rel, zip_rel in ASSET_SPECS:
        ready = asset_is_ready(asset_id, marker_rel, base)
        assets[asset_id] = {
            "ready": ready,
            "marker": marker_rel,
            "zip": zip_rel,
            "path": str(Path(marker_rel).parent).replace("\\", "/"),
            "size_bytes": asset_size_bytes(asset_id, marker_rel, zip_rel, base),
        }
        if not ready:
            all_ready = False
            hints.append(f"missing_{asset_id}")
    if not any(packages.values()):
        hints.append("media_packages_disabled")
    work = base / "resource/.asset-operations"
    download_allowed = (
        mode == "source"
        and (base / "resource").is_dir()
        and os.access(base / "resource", os.W_OK)
        and not work.is_symlink()
        and (not work.exists() or (work.is_dir() and os.access(work, os.W_OK)))
    )
    delete_allowed = download_allowed
    if mode == "docker":
        hints.append("docker_use_latest_image")
    elif not download_allowed and not all_ready:
        hints.append("download_not_allowed")
    return MediaAssetStatus(
        deploy_mode=mode,
        media_packages_enabled=packages,
        assets=assets,
        all_media_assets_ready=all_ready,
        hints=hints,
        download_allowed=download_allowed,
        delete_allowed=delete_allowed,
    )


def _extract_zip(zip_path: Path, target_dir: Path, marker: Path, *, aid: str, base: Path) -> None:
    expected = _manifest()["assets"][aid]
    extract_validated_zip(
        zip_path,
        target_dir,
        marker,
        aid=aid,
        base=base,
        expected=expected,
        on_before_swap=lambda: _mark_asset_changed(base, aid),
        content_ready_fn=asset_content_ready,
    )


def urlretrieve(url: str, filename: Path, *, reporthook=None, max_bytes: int | None = None):
    """Bounded transport, no unbounded body beyond publisher compressed size."""
    request = Request(url, headers={"Accept-Encoding": "identity"})  # noqa: S310 — trusted server-configured asset source
    with urlopen(request, timeout=30) as response, filename.open("wb") as stream:  # noqa: S310
        declared = int(response.headers.get("Content-Length") or 0)
        if max_bytes is not None and declared and declared != max_bytes:
            raise ValueError("asset_archive_size_mismatch")
        block_size = 1024 * 1024
        total = 0
        block_count = 0
        while chunk := response.read(block_size):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ValueError("asset_archive_size_mismatch")
            stream.write(chunk)
            block_count += 1
            if reporthook:
                reporthook(block_count, block_size, max_bytes or declared)
        stream.flush()
        os.fsync(stream.fileno())
    return str(filename), None


def download_and_extract_missing(
    *,
    root: Path | None = None,
    progress: list[str] | None = None,
    asset_ids: list[str] | None = None,
    on_progress: Callable[[str, int, str], None] | None = None,
    _locked: bool = False,
) -> None:
    """同步下载并解压缺失资产（供脚本/job 调用）。

    ``on_progress(line, progress_percent, message)`` 可选；``line`` 空串表示仅刷新百分比。
    """
    base = repo_root(root)
    log = progress if progress is not None else []

    def emit(line: str, percent: int, message: str) -> None:
        if line:
            log.append(line)
        if on_progress is not None:
            on_progress(line, int(percent), message)

    wanted = set(normalize_asset_ids(asset_ids))
    if not _locked:
        with ExitStack() as stack:
            for aid in sorted(wanted):
                stack.enter_context(asset_lock(_work_dir(base), aid, wait=True))
            return download_and_extract_missing(
                root=base, progress=log, asset_ids=list(wanted), on_progress=on_progress, _locked=True
            )
    for aid, marker_rel, _ in ASSET_SPECS:
        if aid in wanted:
            marker = base / marker_rel
            _recover_backup(marker.parent, _work_dir(base) / f"{aid}.backup")
            if not marker.exists() and asset_content_ready(aid, base):
                marker.touch()
    pending = [
        (asset_id, marker_rel, zip_rel)
        for asset_id, marker_rel, zip_rel in ASSET_SPECS
        if asset_id in wanted and not asset_is_ready(asset_id, marker_rel, base)
    ]
    total = len(pending)
    if total == 0:
        for asset_id, _marker_rel, _zip_rel in ASSET_SPECS:
            if asset_id in wanted:
                emit(f"skip {asset_id}: already extracted", 100, "所选媒体权重已就绪")
        return

    urls = parse_models_txt(base / "Docker" / "models.txt")
    manifest = _manifest()
    for index, (asset_id, marker_rel, zip_rel) in enumerate(pending):
        marker = base / marker_rel
        url = urls.get(zip_rel) or _DEFAULT_URLS.get(zip_rel)
        if not url:
            raise RuntimeError(f"无下载地址: {zip_rel}")
        work = _work_dir(base)
        work.mkdir(parents=True, exist_ok=True)
        zip_path = work / f"{asset_id}.zip"
        meta_path = work / f"{asset_id}.archive.json"
        meta = {"url": url, "manifest_revision": manifest["revision"], **manifest["assets"][asset_id]}
        expected_size = meta["download_bytes"]
        digest = meta["sha256"]
        cached = _read_json(meta_path)
        # Only completed, independently hashed artifacts can be reused. A partial HTTP response is never resumed.
        if (
            cached is None
            or not cached.get("sha256")
            or (digest is None and meta.get("revision") is None)
            or cached.get("source") != meta
            or (digest is not None and cached.get("sha256") != digest)
            or not _valid_archive(zip_path, expected_size=expected_size, digest=cached.get("sha256"))
        ):
            zip_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
        marker.parent.parent.mkdir(parents=True, exist_ok=True)
        start_pct = _asset_progress_percent(index, total, 0.0)
        emit(f"download {asset_id}", start_pct, f"正在下载 {asset_id}…")
        last_pct = start_pct

        def reporthook(blocknum: int, blocksize: int, totalsize: int, *, _i=index, _aid=asset_id) -> None:
            nonlocal last_pct
            if totalsize <= 0:
                return
            within = min(1.0, (blocknum * blocksize) / float(totalsize)) * 0.85
            pct = _asset_progress_percent(_i, total, within)
            if pct <= last_pct:
                return
            last_pct = pct
            emit("", pct, f"正在下载 {_aid}…")

        if not zip_path.exists():
            temp_zip = zip_path.with_suffix(".part")
            temp_zip.unlink(missing_ok=True)
            try:
                if expected_size is not None and shutil.disk_usage(work).free < expected_size + max(
                    64 * 1024**2, expected_size // 20
                ):
                    raise OSError("insufficient_disk")
                urlretrieve(url, temp_zip, reporthook=reporthook, max_bytes=expected_size)
                if not _valid_archive(temp_zip, expected_size=expected_size, digest=digest):
                    raise ValueError("asset_archive_invalid")
                with temp_zip.open("rb") as stream:
                    actual_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                temp_zip.rename(zip_path)
                _atomic_json(meta_path, {"source": meta, "sha256": actual_digest})
            finally:
                temp_zip.unlink(missing_ok=True)
        extract_pct = _asset_progress_percent(index, total, 0.9)
        emit(f"extract {asset_id}", extract_pct, f"正在解压 {asset_id}…")
        _extract_zip(zip_path, marker.parent, marker, aid=asset_id, base=base)
        zip_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        done_pct = _asset_progress_percent(index, total, 1.0)
        emit(f"ready {asset_id}", done_pct, f"已完成 {asset_id}")


def delete_assets(
    *, assets: list[str], root: Path | None = None, retain_capabilities: list[str] | None = None
) -> dict[str, Any]:
    """删除指定资源包的 zip、标记与已解压内容（仅 source）。"""
    status = collect_asset_status(root)
    if not status.delete_allowed:
        raise PermissionError("当前部署不允许通过 API 删除媒体权重（Docker 请改卷或换镜像）")
    base = repo_root(root)
    selected = normalize_asset_ids(assets)
    if retain_capabilities is not None:
        dependencies = _manifest()["capabilities"]
        if set(retain_capabilities) - set(dependencies):
            raise ValueError("unknown_capability")
        retained = {aid for capability in retain_capabilities for aid in dependencies[capability]}
        if retained.intersection(selected):
            raise PermissionError("asset_required_by_capability")
    with ExitStack() as stack:
        for aid in sorted(selected):
            stack.enter_context(asset_lock(_work_dir(base), aid))
        return _delete_locked(base, selected)


def _delete_locked(base: Path, selected: list[str]) -> dict[str, Any]:
    deleted: list[str] = []
    for asset_id, marker_rel, zip_rel in ASSET_SPECS:
        if asset_id not in selected:
            continue
        marker = base / marker_rel
        zip_path = base / zip_rel
        _mark_asset_changed(base, asset_id)
        zip_path.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        if asset_id == "chat":
            models = base / "resource/chat/models"
            for child in list(models.iterdir()) if models.is_dir() else []:
                if child.name in {".extracted", "models.zip", ".gitignore"}:
                    continue
                _safe_rmtree(child)
        elif asset_id == "sing_pallas":
            pallas = base / "resource/sing/models/pallas"
            for child in list(pallas.iterdir()) if pallas.is_dir() else []:
                if child.name in {".extracted", "pallas.zip", ".gitignore"}:
                    continue
                _safe_rmtree(child)
        elif asset_id == "sing_pretrain":
            pretrain = base / "resource/sing/models/pretrain"
            for child in list(pretrain.iterdir()) if pretrain.is_dir() else []:
                if child.name in {".extracted", "pretrain.zip", ".gitignore"}:
                    continue
                _safe_rmtree(child)
        elif asset_id == "tts":
            tts_root = base / "resource/tts"
            for name in ("pretrained_models", "GPT_SoVITS", "ref_audio"):
                _safe_rmtree(tts_root / name)
            # 保留其它脚本/配置；标记与 zip 已删
        work = _work_dir(base)
        for name in (f"{asset_id}.backup", f"{asset_id}.candidate", f"{asset_id}.validation"):
            _safe_rmtree(work / name)
        for name in (f"{asset_id}.zip", f"{asset_id}.part", f"{asset_id}.archive.json"):
            (work / name).unlink(missing_ok=True)
        deleted.append(asset_id)
        logger.info("media assets deleted {}", asset_id)
    return {"deleted": deleted, "status": collect_asset_status(base).as_dict(), "restart_required": bool(deleted)}


def get_download_job(job_id: str, root: Path | None = None) -> dict[str, Any] | None:
    if len(job_id) != 32 or any(ch not in "0123456789abcdef" for ch in job_id):
        return None
    base = repo_root(root)
    payload = _read_json(_job_path(base, job_id))
    if payload and payload["state"] == "running":
        # Inference can hold asset locks after the downloader has exited.
        try:
            with asset_lock(_work_dir(base), f"job-{job_id}"):
                payload = _read_json(_job_path(base, job_id))
                if payload and payload["state"] == "running":
                    payload.update(
                        state="failed", error="interrupted", message="下载中断，请重新检查", updated_at=time.time()
                    )
                    _publish_job(base, payload)
        except AssetBusyError:
            pass
    return payload


def start_download_job(
    *, root: Path | None = None, assets: list[str] | None = None, automatic: bool = False
) -> dict[str, Any]:
    base = repo_root(root)
    if not collect_asset_status(base).download_allowed:
        raise PermissionError("asset_write_not_allowed")
    selected = sorted(normalize_asset_ids(assets))
    if automatic:
        manifest = _manifest()["assets"]
        if any(
            not manifest[aid].get("sha256")
            or not manifest[aid].get("download_bytes")
            or not manifest[aid].get("revision")
            for aid in selected
        ):
            raise PermissionError("asset_integrity_unknown")
    with asset_lock(_work_dir(base), "registry", wait=True):
        return _start_download_job(base, selected)


def _start_download_job(base: Path, selected: list[str]) -> dict[str, Any]:
    stack = ExitStack()
    try:
        for aid in selected:
            stack.enter_context(asset_lock(_work_dir(base), aid))
    except AssetBusyError:
        stack.close()
        for aid in selected:
            active = _active_job(base, aid)
            if active and active["state"] == "running" and sorted(active["assets"]) == selected:
                return active
        raise
    try:
        for aid, marker, _ in ASSET_SPECS:
            if aid in selected:
                _recover_backup((base / marker).parent, _work_dir(base) / f"{aid}.backup")
    except BaseException:
        stack.close()
        raise
    job_id = uuid.uuid4().hex
    missing = [aid for aid, marker, _ in ASSET_SPECS if aid in selected and not asset_is_ready(aid, marker, base)]
    payload: dict[str, Any] = {
        "job_id": job_id,
        "state": "running" if missing else "done",
        "message": "正在下载媒体权重…" if missing else "所选媒体权重已就绪，无需下载",
        "assets": selected,
        "lines": [],
        "error": "",
        "progress_percent": 2 if missing else 100,
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    try:
        if missing:
            stack.enter_context(asset_lock(_work_dir(base), f"job-{job_id}"))
        _publish_job(base, payload)
        for aid in selected:
            _atomic_json(_work_dir(base) / f"{aid}.owner.json", {"job_id": job_id})
    except BaseException:
        stack.close()
        raise
    if not missing:
        stack.close()
        return payload

    def worker() -> None:
        lines: list[str] = []

        def update(**fields: Any) -> None:
            payload.update(fields, updated_at=time.time())
            _publish_job(base, payload)

        def on_progress(line: str, percent: int, message: str) -> None:
            update(lines=lines[-120:], progress_percent=percent, message=message)

        try:
            download_and_extract_missing(
                root=base, progress=lines, asset_ids=missing, on_progress=on_progress, _locked=True
            )
            update(
                state="done",
                message="媒体权重下载完成，使用新模型前需重启 Worker",
                progress_percent=100,
                error="",
                restart_required=True,
            )
        except Exception as exc:
            logger.warning("media asset download failed: {}", type(exc).__name__)
            update(state="failed", message="媒体权重下载失败", error="asset_download_failed")
        finally:
            stack.close()

    try:
        threading.Thread(target=worker, name=f"media-assets-{job_id[:8]}", daemon=True).start()
    except BaseException:
        stack.close()
        raise
    return dict(payload)


def run_asset_cli() -> None:
    import sys  # noqa: PLC0415

    base = repo_root()
    selected = sorted(normalize_asset_ids(sys.argv[1:] or None))
    # Docker startup is an explicit local process, never an HTTP write permission.
    with asset_lock(_work_dir(base), "registry", wait=True):
        job = _start_download_job(base, selected)
    while job["state"] == "running":
        time.sleep(0.5)
        job = get_download_job(job["job_id"], base)
        if job is None:
            raise RuntimeError("asset_job_missing")
    if job["state"] != "done":
        raise RuntimeError(job.get("error") or "asset_download_failed")
