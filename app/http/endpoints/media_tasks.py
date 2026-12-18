from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from app.http.api_errors import MEDIA_TASK_NOT_FOUND
from app.media.execution import emit_execution_progress
from app.media.runtime import (
    get_media_task,
    list_media_tasks,
    media_task_runtime_status,
    submit_media_task,
)
from app.schemas.media_task_api import (
    MediaCapabilityId,
    MediaTaskListResponse,
    MediaTaskRuntimeStatus,
    MediaTaskStatus,
    MediaTaskSubmitRequest,
    MediaTaskSubmitResponse,
    TaskState,
)

router = APIRouter()


@router.post("/media/tasks", response_model=MediaTaskSubmitResponse)
async def post_media_task(body: MediaTaskSubmitRequest) -> MediaTaskSubmitResponse:
    dispatched = False

    def on_dispatched() -> None:
        nonlocal dispatched
        dispatched = True

    response = await asyncio.to_thread(submit_media_task, body, on_dispatched=on_dispatched)
    if dispatched:
        await emit_execution_progress(body.request_id, "queued", "completed")
    return response


@router.get("/media/tasks", response_model=MediaTaskListResponse)
def get_media_task_list(
    capability: MediaCapabilityId | None = None,
    state: TaskState | None = None,
    request_id: Annotated[str | None, Query(max_length=128)] = None,
    submitted_after: Annotated[float | None, Query(ge=0)] = None,
    submitted_before: Annotated[float | None, Query(ge=0)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> MediaTaskListResponse:
    if submitted_after is not None and submitted_before is not None and submitted_after > submitted_before:
        raise HTTPException(status_code=422, detail="invalid submission interval")
    return list_media_tasks(
        capability=capability,
        state=state,
        request_id=request_id,
        submitted_after=submitted_after,
        submitted_before=submitted_before,
        offset=offset,
        limit=limit,
    )


@router.get("/media/tasks/runtime", response_model=MediaTaskRuntimeStatus)
def get_media_task_runtime() -> MediaTaskRuntimeStatus:
    return media_task_runtime_status()


@router.get("/media/tasks/{task_id}", response_model=MediaTaskStatus)
def get_media_task_status(task_id: str) -> MediaTaskStatus:
    status = get_media_task(task_id)
    if status is None:
        raise HTTPException(status_code=404, detail=MEDIA_TASK_NOT_FOUND)
    return status
