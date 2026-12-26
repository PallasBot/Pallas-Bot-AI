from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from fastapi import FastAPI

from app.core.logger import logger
from app.core.startup_report import emit_startup_summary, register_startup_fact
from app.http.middleware import APIRequestBoundaryMiddleware
from app.http.routers import build_api_router, resolve_enabled_endpoints
from app.http.v1_router import build_v1_router
from app.media.runtime import reconcile_media_tasks_periodically
from app.version import VERSION

if TYPE_CHECKING:
    from collections.abc import Iterable

API_VERSION = VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    enabled_endpoints = set(app.state.enabled_endpoints)
    register_startup_fact("endpoints", ",".join(sorted(enabled_endpoints)) or "none")
    emit_startup_summary(api_version=API_VERSION, role="api")
    reconciler = None
    if enabled_endpoints.intersection({"media_tasks", "sing", "tts"}):
        reconciler = asyncio.create_task(reconcile_media_tasks_periodically(), name="media-reconciliation")
    try:
        yield
    finally:
        if reconciler is not None:
            reconciler.cancel()
            with suppress(asyncio.CancelledError):
                await reconciler
        logger.info("AI service stopped")


def create_app(*, enabled_endpoints: Iterable[str] | None = None) -> FastAPI:
    selected = resolve_enabled_endpoints(frozenset(enabled_endpoints) if enabled_endpoints is not None else None)
    app = FastAPI(
        lifespan=lifespan,
        title="Pallas Bot AI",
        description="媒体侧车 API。`/api` 与 `/v1` 的业务路由均需 Bearer 鉴权。",
        version=API_VERSION,
    )
    app.add_middleware(APIRequestBoundaryMiddleware)
    app.state.enabled_endpoints = selected
    app.include_router(build_api_router(selected), prefix="/api")
    app.include_router(build_v1_router(selected), prefix="/v1")

    @app.get("/live", include_in_schema=False)
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    def health_check():
        payload = {
            "status": "ok",
            "api_version": API_VERSION,
            "api": {
                "legacy_prefix": "/api",
                "recommended_prefix": "/v1",
                "deprecated_prefix": "/api",
            },
        }
        if "media_tasks" in selected:
            from app.media.runtime import media_task_runtime_status  # noqa: PLC0415

            payload["media_tasks"] = media_task_runtime_status().model_dump()
        if "tts" in selected:
            from app.media.health import tts_runtime_snapshot  # noqa: PLC0415

            payload["tts"] = tts_runtime_snapshot()
        return payload

    app.add_api_route("/health", health_check, methods=["GET"])
    app.add_api_route("/api/health", health_check, methods=["GET"])

    return app
