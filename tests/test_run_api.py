from __future__ import annotations

from pathlib import Path

from app.core.config import Settings
from app.run_api import parse_reload_dirs


def test_parse_reload_dirs_splits_comma_list() -> None:
    assert parse_reload_dirs("app/http,app/core") == ["app/http", "app/core"]
    assert parse_reload_dirs(" app/http , ") == ["app/http"]
    assert parse_reload_dirs("") == []


def test_default_reload_dirs_point_to_existing_packages() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dirs = parse_reload_dirs(Settings(_env_file=None).uvicorn_reload_dirs)
    assert dirs == ["app/http", "app/core", "app/media", "app/schemas"]
    assert all((repo_root / d).is_dir() for d in dirs)
