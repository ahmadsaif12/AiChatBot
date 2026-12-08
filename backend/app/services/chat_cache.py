"""Redis caching of complete chat responses.

A repeated question (same tenant, domain, normalized question, filters and
conversation context) is answered straight from Redis without calling the LLM
or the MCP server. Keys are digests, so Redis inspection does not expose the
question or business context. Entries expire (TTL) and are invalidated when
the underlying financial data changes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import structlog
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.services.report_cache import AsyncCacheClient, get_redis_client

log = structlog.get_logger(__name__)

_PREFIX = "chat-response:v1:"
_CACHE_ERRORS = (OSError, RuntimeError, RedisError)
_WHITESPACE = re.compile(r"\s+")


def normalize_question(question: str) -> str:
    """Lowercase, collapse whitespace, and strip edge punctuation."""
    return _WHITESPACE.sub(" ", question.strip().lower()).strip(" ?.!।,")


def build_chat_cache_key(
    *,
    tenant_id: str,
    domain: str | None,
    question: str,
    filters: Mapping[str, Any] | None = None,
) -> str:
    """Deterministic, non-sensitive key for a semantically identical request."""
    if not tenant_id:
        raise ValueError("tenant_id is required for chat caching")
    scope = {
        "tenant_id": tenant_id,
        "domain": domain or "",
        "question": normalize_question(question),
        "filters": filters or {},
    }
    canonical = json.dumps(scope, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{_PREFIX}{digest}"


def cache_tenant_id() -> str:
    """Tenant scope for cache isolation.

    Authentication/tenancy is not implemented yet, so the deployment's finance
    MCP connection identifies the tenant. Phase 2 must replace this with the
    authenticated user's tenant.
    """
    return get_settings().mcp_url_for("finance")


class ChatResponseCache:
    """Read/write complete chat responses with a bounded lifetime."""

    def __init__(self, client: AsyncCacheClient, *, ttl_seconds: int) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be greater than zero")
        self._client = client
        self._ttl_seconds = ttl_seconds

    async def get(
        self,
        *,
        tenant_id: str,
        domain: str | None,
        question: str,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        key = build_chat_cache_key(
            tenant_id=tenant_id, domain=domain, question=question, filters=filters
        )
        try:
            cached = await self._client.get(key)
        except _CACHE_ERRORS:
            log.warning("chat_cache_read_failed")
            return None
        if cached is None:
            return None
        serialized = cached.decode("utf-8") if isinstance(cached, bytes) else cached
        try:
            payload = json.loads(serialized)
        except json.JSONDecodeError:
            log.warning("chat_cache_corrupt_entry")
            return None
        return payload if isinstance(payload, dict) else None

    async def set(
        self,
        *,
        tenant_id: str,
        domain: str | None,
        question: str,
        response: Mapping[str, Any],
        filters: Mapping[str, Any] | None = None,
    ) -> None:
        key = build_chat_cache_key(
            tenant_id=tenant_id, domain=domain, question=question, filters=filters
        )
        try:
            await self._client.set(
                key,
                json.dumps(response, separators=(",", ":")),
                ex=self._ttl_seconds,
            )
        except (TypeError, *_CACHE_ERRORS):
            log.warning("chat_cache_write_failed")

    async def invalidate_all(self) -> int:
        """Drop every cached chat response (financial data changed)."""
        deleted = 0
        try:
            async for key in self._client.scan_iter(match=f"{_PREFIX}*"):
                await self._client.delete(key)
                deleted += 1
        except _CACHE_ERRORS:
            log.warning("chat_cache_invalidation_failed")
            return deleted
        if deleted:
            log.info("chat_cache_invalidated", entries=deleted)
        return deleted


@lru_cache
def get_chat_cache() -> ChatResponseCache:
    """Return the process-wide chat cache (shared Redis connection pool)."""
    settings = get_settings()
    return ChatResponseCache(get_redis_client(), ttl_seconds=settings.chat_cache_ttl_seconds)
