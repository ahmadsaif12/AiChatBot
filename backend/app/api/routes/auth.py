"""Login endpoint.

When ``APP_MYOMS_LOGIN_URL`` is configured, credentials are forwarded
server-side to the myoms login form (``txtUserName`` / ``txtUserPassword``,
per the reference prototype); the password is never stored or logged. A
response that re-renders the login form (still containing the password
field) is treated as rejected credentials.

Without that configuration, development mode uses a dummy local login
(`APP_DEV_LOGIN_USERNAME` / `APP_DEV_LOGIN_PASSWORD`, default
admin/admin123) so the Settings → Login → Chat flow can be exercised
locally. That never applies outside development. Real myoms verification
must be confirmed against the live endpoint before production use.
"""

import httpx
import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core.config import get_settings

log = structlog.get_logger(__name__)
settings = get_settings()
router = APIRouter(prefix=f"{settings.api_v1_prefix}/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=500)


class LoginResponse(BaseModel):
    success: bool
    mode: str
    warning: str | None = None


@router.post(
    "/login",
    response_model=LoginResponse,
    summary="Verify credentials with myoms (or accept in local development)",
)
async def login(payload: LoginRequest) -> LoginResponse:
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=422, detail="username must not be empty")

    if settings.myoms_login_url:
        try:
            async with httpx.AsyncClient(
                timeout=settings.ai_timeout_seconds, follow_redirects=True
            ) as client:
                response = await client.post(
                    settings.myoms_login_url,
                    data={"txtUserName": username, "txtUserPassword": payload.password},
                )
        except httpx.HTTPError as exc:
            log.warning("login_upstream_failed", error_type=type(exc).__name__)
            raise HTTPException(status_code=502, detail="Login service unavailable") from exc
        # A rejected login re-renders the form (password field present again).
        if response.status_code == 200 and "txtUserPassword" not in response.text:
            return LoginResponse(success=True, mode="myoms")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    if settings.environment == "development":
        if (
            username == settings.dev_login_username
            and payload.password == settings.dev_login_password.get_secret_value()
        ):
            return LoginResponse(success=True, mode="development")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    raise HTTPException(status_code=503, detail="Login is not configured on the server")
