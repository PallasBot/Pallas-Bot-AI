"""Shared process environment for the installer and service controller."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def child_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME"):
        env.pop(key, None)
    if sys.platform == "linux" and not (env.get("CUDA_HOME") and Path(env["CUDA_HOME"]).is_dir()):
        local = Path("/usr/local")
        versions = [
            p for p in local.glob("cuda-12.*") if p.is_dir() and all(n.isdigit() for n in p.name[8:].split("."))
        ]
        if versions:
            env["CUDA_HOME"] = str(max(versions, key=lambda p: tuple(map(int, p.name[8:].split(".")))))
        elif (local / "cuda").is_dir():
            env["CUDA_HOME"] = str(local / "cuda")
    return env
