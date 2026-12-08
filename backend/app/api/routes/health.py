from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(tags=["system"])


class HealthResponse(BaseModel):
    status: str
    service: str
    timestamp: datetime


@router.get("/health", response_model=HealthResponse, summary="Liveness health check")
async def health_check() -> HealthResponse:
    """Return process liveness without exposing infrastructure details."""
    return HealthResponse(status="ok", service="backend", timestamp=datetime.now(UTC))
