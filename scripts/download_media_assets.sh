#!/usr/bin/env bash
# CLI and API use the same asset transaction/lock.
set -euo pipefail
ROOT="${PALLAS_AI_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
cd "$ROOT"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  exec "$ROOT/.venv/bin/python" -c 'from app.media.assets import run_asset_cli; run_asset_cli()' "$@"
fi
exec uv run --no-sync python -c 'from app.media.assets import run_asset_cli; run_asset_cli()' "$@"
