from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.http.deps.api_auth import require_api_bearer_token
from app.media.services.service_logs import ServiceLogKind, read_service_log

router = APIRouter(prefix="/ops", tags=["ops"], dependencies=[Depends(require_api_bearer_token)])


@router.get("/logs")
def service_logs_endpoint(
    kind: ServiceLogKind = "uvicorn",
    n: Annotated[int, Query(ge=1, le=2000)] = 200,
) -> dict[str, object]:
    return read_service_log(kind, n)
