from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.http.api_errors import MEDIA_TASK_NOT_FOUND
from app.media.execution import emit_execution_progress
from app.media.runtime import (
    get_media_task,
    media_task_runtime_status,
    submit_media_task,
)
from app.schemas.media_task_api import (
    MediaTaskRuntimeStatus,
    MediaTaskStatus,
    MediaTaskSubmitRequest,
    MediaTaskSubmitResponse,
)

router = APIRouter()


@router.post("/media/tasks", response_model=MediaTaskSubmitResponse)
async def post_media_task(body: MediaTaskSubmitRequest) -> MediaTaskSubmitResponse:
    response = submit_media_task(body)
    if response.result_state == "accepted":
        await emit_execution_progress(body.request_id, "queued", "completed")
    return response


@router.get("/media/tasks/runtime", response_model=MediaTaskRuntimeStatus)
async def get_media_task_runtime() -> MediaTaskRuntimeStatus:
    return media_task_runtime_status()


@router.get("/media/tasks/{task_id}", response_model=MediaTaskStatus)
async def get_media_task_status(task_id: str) -> MediaTaskStatus:
    status = get_media_task(task_id)
    if status is None:
        raise HTTPException(status_code=404, detail=MEDIA_TASK_NOT_FOUND)
    return status
