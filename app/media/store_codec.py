"""媒体任务记录数据结构与序列化/规范化编解码。"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from app.schemas.runtime_api import RuntimeErrorBody

MediaCapabilityId = Literal["media.sing", "media.tts", "media.play", "media.request", "media.draw"]
MEDIA_CAPABILITIES = frozenset({"media.sing", "media.tts", "media.play", "media.request", "media.draw"})
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "timeout"})
METADATA_FIELDS = frozenset({
    "song_id",
    "speaker",
    "key",
    "chunk_index",
    "sing_length",
    "text_chars",
    "file_size",
    "celery_task_id",
})
MEDIA_STAGES = frozenset({
    "queued",
    "cache_hit",
    "select_song",
    "download",
    "slice",
    "separate",
    "svc",
    "mix",
    "splice",
    "synthesize",
    "load_song",
    "worker",
})
STAGE_FAILURE_CLASSES = {
    "download": "download_failed",
    "slice": "slice_failed",
    "separate": "separation_failed",
    "svc": "svc_failed",
    "mix": "mix_failed",
    "splice": "splice_failed",
    "select_song": "song_selection_failed",
    "load_song": "song_load_failed",
    "synthesize": "synthesis_failed",
}


@dataclass
class MediaTaskRecord:
    task_id: str
    request_id: str
    capability: MediaCapabilityId
    state: str
    provider_id: str
    backend_id: str
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    failure_class: str | None = None
    error: RuntimeErrorBody | None = None
    data: dict[str, Any] | None = None
    celery_task_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    bot_callback_notified: bool = False
    callback_state: str | None = None
    callback_finished_at: float | None = None
    callback_result_code: str | None = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0
    submission_fingerprint: str | None = None
    dispatch_confirmed_at: float | None = None
    execution_observed_at: float | None = None
    execution_attempt_id: str | None = None
    last_progress_at: float | None = None
    # Reconciliation supplies an observation cutoff, not a measured finish.
    result_observed: bool = False


@dataclass(frozen=True, slots=True)
class TaskSummary:
    task_id: str
    submitted_at: float
    capability: str
    state: str
    request_id: str


def public_metadata(data: Any) -> dict[str, Any]:
    """Keep only bounded media descriptors, never raw prompts, text, token or paths."""
    if not isinstance(data, dict):
        return {}
    result: dict[str, Any] = {}
    for key in METADATA_FIELDS:
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            result[key] = value
        elif key in {"speaker", "song_id", "celery_task_id"} and isinstance(value, str):
            result[key] = value[:128]
    return result


def record_to_dict(record: MediaTaskRecord) -> dict[str, Any]:
    return {
        "task_id": record.task_id,
        "request_id": record.request_id,
        "capability": record.capability,
        "state": record.state,
        "provider_id": record.provider_id,
        "backend_id": record.backend_id,
        "submitted_at": record.submitted_at,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
        "failure_class": record.failure_class,
        "error": record.error.model_dump() if record.error is not None else None,
        "data": public_metadata(record.data) if record.data is not None else None,
        "celery_task_id": record.celery_task_id,
        "payload": public_metadata(record.payload),
        "bot_callback_notified": record.bot_callback_notified,
        "callback_state": record.callback_state,
        "callback_finished_at": record.callback_finished_at,
        "callback_result_code": record.callback_result_code,
        "stages": record.stages,
        "updated_at": record.updated_at,
        "submission_fingerprint": record.submission_fingerprint,
        "dispatch_confirmed_at": record.dispatch_confirmed_at,
        "execution_observed_at": record.execution_observed_at,
        "execution_attempt_id": record.execution_attempt_id,
        "last_progress_at": record.last_progress_at,
        "result_observed": record.result_observed,
    }


def normalize_stages(raw: Any) -> list[dict[str, Any]]:
    stages: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return stages
    for item in raw:
        if not isinstance(item, dict):
            continue
        stage = str(item.get("stage") or item.get("name") or "").strip()
        status = str(item.get("status") or "completed").strip()
        if stage not in MEDIA_STAGES or status not in {"started", "completed", "failed"}:
            continue
        try:
            at = float(item.get("at") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(at) or at < 0:
            continue
        detail = item.get("detail")
        safe_detail = stage == "cache_hit" and isinstance(detail, str) and detail in {"full", "chunk", "mix"}
        failure_detail = item.get("failure_detail")
        if not isinstance(failure_detail, str) or status != "failed":
            failure_detail = None
        row = {
            "stage": stage,
            "status": status,
            "at": at,
            "detail": detail if safe_detail else None,
        }
        if failure_detail:
            row["failure_detail"] = failure_detail[:240]
        event_id = item.get("event_id")
        if isinstance(event_id, str) and re.fullmatch(r"[A-Za-z0-9:_-]{1,96}", event_id):
            row["event_id"] = event_id
        failure_class = STAGE_FAILURE_CLASSES.get(stage)
        if status == "failed" and failure_class is not None:
            row["failure_class"] = failure_class
        stages.append(row)
    return stages[-100:]


def choice(value: Any, values: set[str]) -> str | None:
    return value if isinstance(value, str) and value in values else None


def optional_timestamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def record_from_dict(data: dict[str, Any]) -> MediaTaskRecord | None:
    task_id = str(data.get("task_id") or "").strip()
    if not task_id:
        return None
    error_raw = data.get("error")
    error = RuntimeErrorBody.model_validate(error_raw) if isinstance(error_raw, dict) else None
    if error is not None:
        # Historical runtime errors may contain upstream exception text; never re-expose it.
        error.message = "media task failed"
    capability = str(data.get("capability") or "").strip()
    state = str(data.get("state") or "queued")
    if capability not in MEDIA_CAPABILITIES or state not in {"pending", "queued", "running", *TERMINAL_STATES}:
        return None
    submitted_at = optional_timestamp(data.get("submitted_at"))
    if submitted_at is None:
        # Without a credible submission timestamp no observation deadline is
        # meaningful. Do not synthesize a new submission on each query.
        return None
    return MediaTaskRecord(
        task_id=task_id,
        request_id=str(data.get("request_id") or ""),
        capability=capability,  # type: ignore[arg-type]
        state=state,
        provider_id=str(data.get("provider_id") or ""),
        backend_id=str(data.get("backend_id") or ""),
        submitted_at=submitted_at,
        started_at=optional_timestamp(data.get("started_at")),
        finished_at=optional_timestamp(data.get("finished_at")),
        failure_class=str(data["failure_class"]) if data.get("failure_class") else None,
        error=error,
        data=public_metadata(data.get("data")) if isinstance(data.get("data"), dict) else None,
        celery_task_id=str(data["celery_task_id"]) if data.get("celery_task_id") else None,
        payload=public_metadata(data.get("payload")),
        bot_callback_notified=bool(data.get("bot_callback_notified")),
        callback_state=choice(data.get("callback_state"), {"acknowledged", "rejected", "unknown"}),
        callback_finished_at=optional_timestamp(data.get("callback_finished_at")),
        callback_result_code=choice(data.get("callback_result_code"), {"ok", "failed", "ignored"}),
        stages=normalize_stages(data.get("stages")),
        updated_at=optional_timestamp(data.get("updated_at")) or submitted_at,
        submission_fingerprint=data.get("submission_fingerprint")
        if isinstance(data.get("submission_fingerprint"), str)
        else None,
        dispatch_confirmed_at=optional_timestamp(data.get("dispatch_confirmed_at")),
        execution_observed_at=optional_timestamp(data.get("execution_observed_at")),
        execution_attempt_id=data["execution_attempt_id"]
        if isinstance(data.get("execution_attempt_id"), str)
        and re.fullmatch(r"[a-f0-9]{32}", data["execution_attempt_id"])
        else None,
        last_progress_at=optional_timestamp(data.get("last_progress_at")),
        result_observed=bool(data.get("result_observed")),
    )


def decode_record(raw: str | bytes | None) -> MediaTaskRecord | None:
    try:
        data = json.loads(raw) if raw else None
        return record_from_dict(data) if isinstance(data, dict) else None
    except (TypeError, ValueError, OverflowError):
        return None
