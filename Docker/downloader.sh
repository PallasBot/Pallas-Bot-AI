#!/usr/bin/env bash
set -euo pipefail
cd /server
exec /server/.venv/bin/python -c 'from app.media.assets import run_asset_cli; run_asset_cli()' "$@"
