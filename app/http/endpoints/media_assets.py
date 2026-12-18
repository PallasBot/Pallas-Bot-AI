from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.media.assets import (
    collect_asset_status,
    delete_assets,
    get_download_job,
    manifest_status,
    start_download_job,
)
from app.media.readiness import readiness_snapshot

router = APIRouter(prefix="/media/assets", tags=["media-assets"])


class MediaAssetsDownloadBody(BaseModel):
    automatic: bool = False
    assets: list[str] | None = Field(
        default=None,
        description="要下载的资源包 id；缺省为全部缺失项",
    )


class MediaAssetsDeleteBody(BaseModel):
    assets: list[str] = Field(min_length=1, description="要删除的资源包 id")
    retain_capabilities: list[str] | None = None


@router.get("/status")
def media_assets_status() -> dict:
    return collect_asset_status().as_dict()


@router.get("/manifest")
def media_assets_manifest(capabilities: str | None = None) -> dict:
    try:
        return manifest_status(capabilities=capabilities.split(",") if capabilities else None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/download")
def media_assets_download(body: MediaAssetsDownloadBody | None = None) -> dict:
    try:
        assets = body.assets if body is not None else None
        return start_download_job(assets=assets, automatic=body.automatic if body else False)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/delete")
def media_assets_delete(body: MediaAssetsDeleteBody) -> dict:
    try:
        return delete_assets(assets=body.assets, retain_capabilities=body.retain_capabilities)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/download/jobs/{job_id}")
def media_assets_download_job(job_id: str) -> dict:
    job = get_download_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


class MediaReadinessProbeBody(BaseModel):
    capabilities: list[str] = Field(min_length=1, max_length=4)
    callback_probe_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


@router.get("/readiness")
def media_readiness_status(capabilities: str = "sing,tts,play,request") -> dict:
    try:
        return readiness_snapshot(capabilities.split(","))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/readiness/probe")
def media_readiness_probe(body: MediaReadinessProbeBody) -> dict:
    try:
        return readiness_snapshot(body.capabilities, execute=True, callback_probe_id=body.callback_probe_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
