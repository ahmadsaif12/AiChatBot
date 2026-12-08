from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from app.api.routes.auth import router as auth_router
from app.api.routes.chat import router as chat_router
from app.api.routes.health import router as health_router
from app.api.routes.reports import router as reports_router
from app.api.routes.settings import router as settings_router
from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()
log = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging(settings.log_level, json_logs=settings.environment != "development")
    if (
        settings.is_production
        and settings.secret_key.get_secret_value() == "replace-me-before-deployment"
    ):
        raise RuntimeError("APP_SECRET_KEY must be configured outside development")
    log.info("application_started", environment=settings.environment)
    yield
    log.info("application_stopped")


def create_app() -> FastAPI:
    """Create the API application without side effects at import time."""
    app = FastAPI(
        title=settings.name,
        version="0.1.0",
        description=(
            "Security boundary for the multi-tenant AI Chatbot MCP Platform. "
            "Financial values are calculated by validated backend services."
        ),
        lifespan=lifespan,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin) for origin in settings.cors_origins],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )
    app.include_router(health_router)
    app.include_router(reports_router)
    app.include_router(settings_router)
    app.include_router(chat_router)
    app.include_router(auth_router)
    return app


app = create_app()
