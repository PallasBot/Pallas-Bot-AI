from __future__ import annotations

import json
from importlib.metadata import PackageNotFoundError, version
from os import getenv
from pathlib import Path

PACKAGE_NAME = "pallas-bot-ai"
_RELEASE_RECEIPT = Path(__file__).resolve().parents[1] / ".pallas-ai-release.json"


def _archive_release_version(receipt_path: Path | None = None) -> str | None:
    target = _RELEASE_RECEIPT if receipt_path is None else receipt_path
    try:
        if target.is_symlink() or not target.is_file() or target.stat().st_size > 65536:
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
        tag = data.get("tag") if isinstance(data, dict) else None
        if isinstance(tag, str) and tag.startswith("v") and len(tag) > 1:
            return tag.removeprefix("v")
    except (OSError, ValueError):
        return None
    return None


def package_version() -> str:
    if image := getenv("PALLAS_AI_VERSION"):
        return image.removeprefix("v")
    try:
        installed = version(PACKAGE_NAME)
        if installed and installed != "0.0.0.dev0":
            return installed
    except PackageNotFoundError:
        pass
    return _archive_release_version() or "0.0.0.dev0"


VERSION = package_version()
