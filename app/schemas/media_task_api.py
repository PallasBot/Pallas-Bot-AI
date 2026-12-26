from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.runtime_api import (
    CircuitState,
    DegradedState,
    HealthState,
    ResultState,
    RuntimeCaller,
    RuntimeContext,
    RuntimeErrorBody,
    RuntimePolicy,
)

MediaCapabilityId = Literal["media.sing", "media.tts", "media.play", "media.request", "media.draw"]
SubmitCapabilityId = Literal["media.sing"]
TaskState = Literal["pending", "queued", "running", "succeeded", "failed", "cancelled", "timeout"]


class SingTaskPayload(BaseModel):
    speaker: str = Field(min_length=1, max_length=64)
    song_id: int = Field(ge=1)
    key: int = 0
    chunk_index: int = Field(default=0, ge=0)
    sing_length: int | None = Field(default=None, ge=1)


class MediaTaskSubmitRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=128)
    capability: SubmitCapabilityId
    caller: RuntimeCaller
    context: RuntimeContext = Field(default_factory=RuntimeContext)
    policy: RuntimePolicy = Field(default_factory=RuntimePolicy)
    payload: dict[str, Any]


class MediaTaskSubmitResponse(BaseModel):
    request_id: str
    result_state: ResultState
    capability: MediaCapabilityId
    task_id: str | None = None
    provider_id: str | None = None
    backend_id: str | None = None
    data: dict[str, Any] | None = None
    error: RuntimeErrorBody | None = None


class MediaTaskStatus(BaseModel):
    task_id: str
    request_id: str
    capability: MediaCapabilityId
    state: TaskState
    provider_id: str
    backend_id: str
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    queue_wait_ms: int | None = None
    task_runtime_ms: int | None = None
    failure_class: str | None = None
    error: RuntimeErrorBody | None = None
    data: dict[str, Any] | None = None
    stages: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    data_source: Literal["redis", "memory"] | None = None
    callback_state: Literal["acknowledged", "rejected", "unknown"] | None = None
    callback_finished_at: float | None = None
    callback_result_code: Literal["ok", "failed", "ignored"] | None = None


class MediaTaskListResponse(BaseModel):
    total: int
    count: int
    offset: int
    limit: int
    data_source: Literal["redis", "memory"]
    items: list[MediaTaskStatus] = Field(default_factory=list)


class MediaTaskCapabilityRuntime(BaseModel):
    capability: MediaCapabilityId
    queue_depth: int = 0
    active_tasks: int = 0
    health_state: HealthState = "unknown"


class MediaTaskRuntimeStatus(BaseModel):
    sampled_at: float | None = None
    queue_depth: int = 0
    active_tasks: int = 0
    total_tasks: int = 0
    data_source: Literal["redis", "memory"] = "memory"
    state_counts: dict[str, int] = Field(default_factory=dict)
    health_state: HealthState = "unknown"
    degraded_state: DegradedState = "normal"
    circuit_state: CircuitState = "closed"
    recent_failure_class: str | None = None
    capabilities: list[MediaTaskCapabilityRuntime] = Field(default_factory=list)


def parse_media_task_payload(
    capability: MediaCapabilityId,
    payload: dict[str, Any],
) -> SingTaskPayload:
    if capability != "media.sing":
        msg = f"unsupported capability: {capability}"
        raise ValueError(msg)
    return SingTaskPayload.model_validate(payload)
