from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from os import getenv

PACKAGE_NAME = "pallas-bot-ai"


def package_version() -> str:
    if image := getenv("PALLAS_AI_VERSION"):
        return image.removeprefix("v")
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        return "0.0.0.dev0"


VERSION = package_version()
