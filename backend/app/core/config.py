from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_ROOT_ENV_FILE = _PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables only."""

    model_config = SettingsConfigDict(
        env_file=str(_ROOT_ENV_FILE) if _ROOT_ENV_FILE.exists() else ".env",
        env_file_encoding="utf-8",
        env_prefix="APP_",
        extra="ignore",
        populate_by_name=True,
    )

    name: str = "AI Chatbot MCP Platform API"
    environment: Literal["development", "test", "staging", "production"] = "development"
    log_level: str = "INFO"
    api_v1_prefix: str = "/api/v1"
    secret_key: SecretStr = Field(default=SecretStr("replace-me-before-deployment"))
    cors_origins: list[AnyHttpUrl] = []
    trusted_hosts: list[str] = ["localhost", "127.0.0.1", "testserver"]
    database_url: str = "postgresql+asyncpg://ai_chatbot:ai_chatbot@localhost:5432/ai_chatbot"
    database_url_sync: str = "postgresql+psycopg://ai_chatbot:ai_chatbot@localhost:5432/ai_chatbot"
    redis_url: str = "redis://localhost:6379/0"
    report_cache_ttl_seconds: int = Field(default=300, ge=1)
    # Complete chat responses (LLM + MCP output) are cached separately.
    chat_cache_ttl_seconds: int = Field(default=600, ge=1)
    # The MCP middleware server owns the accounting API URLs (they are read
    # from this process's env there); the backend only needs its address.
    mcp_server_url: str = "http://127.0.0.1:8001/mcp"
    # One MCP server per domain; unset values fall back to mcp_server_url
    # (single-process local development).
    mcp_finance_url: str | None = None
    mcp_sales_url: str | None = None
    mcp_purchase_url: str | None = None
    mcp_inventory_url: str | None = None
    mcp_tax_url: str | None = None
    accounting_timeout_seconds: float = Field(default=30.0, gt=0)
    # Per-completion timeout. Local Ollama prefill of the large intent /
    # answer prompts can exceed 60s under load, which surfaced as a 502
    # ("AI chat service unavailable") even though the tool call had
    # succeeded. 120s lets slow-but-correct local answers finish; fast
    # providers are unaffected. Override with APP_AI_TIMEOUT_SECONDS.
    ai_timeout_seconds: float = Field(default=120.0, gt=0)
    # Optional myoms login endpoint (form fields txtUserName/txtUserPassword).
    # Unset in development: dummy dev login below applies (see auth route).
    myoms_login_url: str | None = None
    dev_login_username: str = "admin"
    dev_login_password: SecretStr = Field(default=SecretStr("admin123"))
    accounting_max_response_bytes: int = Field(default=64 * 1024 * 1024, ge=1)

    openrouter_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"),
    )
    openrouter_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_OPENROUTER_MODEL", "OPENROUTER_MODEL"),
    )
    openrouter_base_url: AnyHttpUrl | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_OPENROUTER_BASE_URL", "OPENROUTER_BASE_URL"),
    )
    openai_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_OPENAI_API_KEY", "OPENAI_API_KEY"),
    )
    openai_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_OPENAI_MODEL", "OPENAI_MODEL"),
    )
    openai_base_url: AnyHttpUrl | None = Field(
        default=None,
        validation_alias=AliasChoices("APP_OPENAI_BASE_URL", "OPENAI_BASE_URL"),
    )

    @property
    def is_production(self) -> bool:
        return self.environment in {"staging", "production"}

    def mcp_url_for(self, domain: str) -> str:
        """MCP server URL for a domain, falling back to the shared default."""
        return getattr(self, f"mcp_{domain}_url", None) or self.mcp_server_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
