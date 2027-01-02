"""媒体权重规格、归档校验与安全解压工具。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

ASSET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("chat", "resource/chat/models/.extracted", "resource/chat/models/models.zip"),
    (
        "sing_pallas",
        "resource/sing/models/pallas/.extracted",
        "resource/sing/models/pallas/pallas.zip",
    ),
    (
        "sing_pretrain",
        "resource/sing/models/pretrain/.extracted",
        "resource/sing/models/pretrain/pretrain.zip",
    ),
    ("tts", "resource/tts/.extracted", "resource/tts/tts.zip"),
)

ASSET_IDS = frozenset(aid for aid, _, _ in ASSET_SPECS)

DEFAULT_ASSET_URLS: dict[str, str] = {
    "resource/chat/models/models.zip": (
        "https://hf-mirror.com/pallasbot/Pallas-Bot/resolve/82c349a5eda03b80fb0d6497331e080e7d02fc16/chat/models/models.zip"
    ),
    "resource/sing/models/pallas/pallas.zip": (
        "https://hf-mirror.com/pallasbot/Pallas-Bot/resolve/82c349a5eda03b80fb0d6497331e080e7d02fc16/sing/models/pallas/pallas.zip"
    ),
    "resource/sing/models/pretrain/pretrain.zip": (
        "https://hf-mirror.com/pallasbot/Pallas-Bot/resolve/82c349a5eda03b80fb0d6497331e080e7d02fc16/sing/models/pretrain/pretrain.zip"
    ),
    "resource/tts/tts.zip": (
        "https://hf-mirror.com/pallasbot/Pallas-Bot/resolve/82c349a5eda03b80fb0d6497331e080e7d02fc16/tts/tts.zip"
    ),
}

_WINDOWS_RESERVED_NAMES = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def work_dir(base: Path) -> Path:
    path = base / "resource/.asset-operations"
    if path.is_symlink():
        raise PermissionError("unsafe_asset_work_path")
    return path


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temp).replace(path)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def parse_models_txt(models_txt: Path) -> dict[str, str]:
    """解析 Docker/models.txt：url 行后跟 out=相对路径。"""
    if not models_txt.is_file():
        return dict(DEFAULT_ASSET_URLS)
    mapping: dict[str, str] = {}
    pending_url = ""
    for raw in models_txt.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("out="):
            out = line[4:].strip()
            if pending_url and out:
                mapping[out] = pending_url
            pending_url = ""
            continue
        if line.startswith(("http://", "https://")):
            pending_url = line
    for key, url in DEFAULT_ASSET_URLS.items():
        mapping.setdefault(key, url)
    return mapping


def nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def asset_content_ready(asset_id: str, base: Path) -> bool:
    """Conservative file presence check; not a model load or live inference."""
    if asset_id == "chat":
        models = base / "resource/chat/models"
        return any(nonempty_file(path) for path in models.glob("*.pth")) and nonempty_file(
            models / "rwkv_vocab_v20230424.txt"
        )
    if asset_id == "sing_pallas":
        return nonempty_file(base / "resource/sing/models/pallas/pallas.pt")
    if asset_id == "sing_pretrain":
        contentvec = base / "resource/sing/models/pretrain/contentvec"
        rmvpe = base / "resource/sing/models/pretrain/rmvpe/model.pt"
        return nonempty_file(rmvpe) and any(nonempty_file(path) for path in contentvec.glob("*.pt"))
    if asset_id == "tts":
        pm = base / "resource/tts/pretrained_models"
        return any(
            nonempty_file(path)
            for pattern in ("*.pth", "*.ckpt", "*.safetensors", "*.bin")
            for path in pm.rglob(pattern)
        )
    return False


def asset_size_bytes(asset_id: str, marker_rel: str, zip_rel: str, base: Path) -> int:
    """估算资源占用：marker 父目录（或已知内容根）+ zip。"""
    total = 0
    zip_path = base / zip_rel
    if zip_path.is_file():
        total += zip_path.stat().st_size
    content_roots: list[Path] = []
    if asset_id == "chat":
        content_roots.append(base / "resource/chat/models")
    elif asset_id == "sing_pallas":
        content_roots.append(base / "resource/sing/models/pallas")
    elif asset_id == "sing_pretrain":
        content_roots.append(base / "resource/sing/models/pretrain")
    elif asset_id == "tts":
        content_roots.append(base / "resource/tts")
    else:
        content_roots.append((base / marker_rel).parent)
    for root in content_roots:
        if not root.exists():
            continue
        if root.is_file():
            total += root.stat().st_size
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.name != zip_path.name:
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
    return total


def normalize_asset_ids(raw: list[str] | None) -> list[str]:
    if raw is None:
        return [aid for aid, _, _ in ASSET_SPECS]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        aid = str(item or "").strip()
        if aid not in ASSET_IDS:
            raise ValueError("unknown_asset")
        if aid in seen:
            continue
        seen.add(aid)
        out.append(aid)
    if not out:
        raise ValueError("assets 为空或无效")
    return out


def recover_backup(target_dir: Path, backup: Path) -> None:
    if backup.exists():
        if target_dir.exists():
            # Activated candidate exists; keep backup until future explicit repair.
            return
        backup.rename(target_dir)


def valid_archive(path: Path, *, expected_size: int | None, digest: str | None) -> bool:
    if not path.is_file() or (expected_size is not None and path.stat().st_size != expected_size):
        return False
    try:
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest is not None and actual != digest:
            return False
        with zipfile.ZipFile(path) as zf:
            return bool(zf.infolist())
    except (OSError, ValueError, zipfile.BadZipFile):
        return False


def asset_progress_percent(index: int, total: int, within: float) -> int:
    """单项下载进度映射到全局 5–95。``within`` 为该项 0..1。"""
    if total <= 0:
        return 100
    frac = max(0.0, min(1.0, float(within)))
    return max(5, min(95, int(5 + 90 * (index + frac) / total)))


def safe_rmtree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.is_file():
        path.unlink(missing_ok=True)


def extract_validated_zip(
    zip_path: Path,
    target_dir: Path,
    marker: Path,
    *,
    aid: str,
    base: Path,
    expected: dict[str, Any],
    on_before_swap: Callable[[], None],
    content_ready_fn: Callable[[str, Path], bool] = asset_content_ready,
) -> None:
    work = work_dir(base)
    if target_dir.is_symlink() or any(
        p.is_symlink() for p in target_dir.parents if p != base and p.is_relative_to(base)
    ):
        raise ValueError("unsafe_asset_path")
    staging = work / f"{aid}.candidate"
    backup = work / f"{aid}.backup"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    recover_backup(target_dir, backup)
    with zipfile.ZipFile(zip_path, "r") as zf:
        seen: set[str] = set()
        files = zf.infolist()
        expanded = sum(item.file_size for item in files)
        if shutil.disk_usage(work).free < expanded + max(64 * 1024**2, expanded // 20):
            raise OSError("insufficient_disk")
        for item in files:
            name = item.filename
            path = PurePosixPath(name)
            if (
                not name
                or "\\" in name
                or path.is_absolute()
                or not path.parts
                or ".." in path.parts
                or any(part.endswith((".", " ")) for part in path.parts)
                or any(part.split(".")[0].upper() in _WINDOWS_RESERVED_NAMES for part in path.parts)
                or any(":" in part for part in path.parts)
                or stat.S_ISLNK(item.external_attr >> 16)
                or str(path).casefold() in seen
                or path.parts[0] in {".extracted", ".gitignore"}
            ):
                raise ValueError("unsafe_archive")
            seen.add(str(path).casefold())
        # Only extract validated member names, CRC checked by ZipExtFile.
        zf.extractall(staging)
    # Validate actual required content at the same relative path expected by workers.
    validation = work / f"{aid}.validation"
    shutil.rmtree(validation, ignore_errors=True)
    relative = target_dir.relative_to(base)
    target = validation / relative
    target.parent.mkdir(parents=True)
    staging.rename(target)
    try:
        if not content_ready_fn(aid, validation):
            raise ValueError("asset_content_invalid")
        # Preserve local tracked metadata and unowned top-level TTS files, never overwrite old weights early.
        if target_dir.exists():
            for child in target_dir.iterdir():
                if child.name == ".gitignore":
                    shutil.copy2(child, target / child.name)
                elif aid == "tts" and child.name not in {
                    "pretrained_models",
                    "GPT_SoVITS",
                    "ref_audio",
                    ".extracted",
                    "tts.zip",
                }:
                    if child.name in {entry.name for entry in target.iterdir()}:
                        continue
                    if child.is_dir():
                        shutil.copytree(child, target / child.name, symlinks=True)
                    elif child.is_file():
                        shutil.copy2(child, target / child.name)
        atomic_json(
            target / marker.name,
            {
                "manifest_version": 1,
                "asset_id": aid,
                "revision": expected.get("revision"),
                "sha256": expected.get("sha256"),
                "download_bytes": expected.get("download_bytes"),
                "verified": bool(
                    expected.get("sha256") and expected.get("download_bytes") and expected.get("revision")
                ),
            },
        )
        if backup.exists():
            shutil.rmtree(backup)
        on_before_swap()
        if target_dir.exists():
            target_dir.rename(backup)
        try:
            target.rename(target_dir)
        except BaseException:
            recover_backup(target_dir, backup)
            raise
    finally:
        shutil.rmtree(validation, ignore_errors=True)
