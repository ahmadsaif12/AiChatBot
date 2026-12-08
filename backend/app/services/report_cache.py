"""Tenant-scoped Redis caching for validated report results.

Report handlers must perform authentication and authorization before using this
cache. The cache key deliberately contains a digest, rather than raw company,
domain or filter values, so Redis key inspection does not expose business
context. Entries expire (TTL), can be invalidated when the underlying
financial data changes, and are isolated per MCP domain and company.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from functools import lru_cache
from typing import Any, Protocol, TypeVar

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings

log = structlog.get_logger(__name__)
T = TypeVar("T")

_CACHE_ERRORS = (OSError, RuntimeError, RedisError)

_RESULT_PREFIX = "report-result:v1:"
_STATS_HITS = "report-cache-stats:v1:hits"
_STATS_MISSES = "report-cache-stats:v1:misses"
_TTL_OVERRIDE = "report-cache-config:v1:ttl"


class AsyncCacheClient(Protocol):
    """The small Redis interface needed by report caching."""

    async def get(self, name: str) -> str | bytes | None: ...

    async def set(self, name: str, value: str, *, ex: int) -> Any: ...

    async def incr(self, name: str) -> int: ...

    async def delete(self, *names: str) -> Any: ...

    def scan_iter(self, match: str) -> AsyncIterator[str]: ...


def build_report_cache_key(
    *,
    company_id: str,
    report_name: str,
    filters: Mapping[str, Any],
    domain: str | None = None,
) -> str:
    """Create a deterministic, non-sensitive cache key for one report request."""
    if not company_id or not report_name:
        raise ValueError("company_id and report_name are required for report caching")

    request_scope = {
        "company_id": company_id,
        "domain": domain,
        "filters": filters,
        "report_name": report_name,
    }
    canonical_scope = json.dumps(request_scope, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical_scope.encode("utf-8")).hexdigest()
    return f"{_RESULT_PREFIX}{digest}"


class ReportCache:
    """Read and cache JSON-compatible report results with a bounded lifetime."""

    def __init__(self, client: AsyncCacheClient, *, ttl_seconds: int) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be greater than zero")
        self._client = client
        self._ttl_seconds = ttl_seconds

    async def effective_ttl(self) -> int:
        """Runtime TTL override (admin panel) or the configured default."""
        try:
            raw = await self._client.get(_TTL_OVERRIDE)
        except _CACHE_ERRORS:
            return self._ttl_seconds
        if raw is None:
            return self._ttl_seconds
        value = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        try:
            ttl = int(value)
        except (TypeError, ValueError):
            return self._ttl_seconds
        return ttl if ttl > 0 else self._ttl_seconds

    async def set_ttl_override(self, ttl_seconds: int | None) -> int:
        """Persist (or clear) a runtime TTL; returns the effective TTL."""
        if ttl_seconds is None:
            await self._client.delete(_TTL_OVERRIDE)
        else:
            if ttl_seconds < 1:
                raise ValueError("ttl_seconds must be greater than zero")
            await self._client.set(_TTL_OVERRIDE, str(ttl_seconds), ex=60 * 60 * 24 * 365)
        return await self.effective_ttl()

    async def _count(self, pattern: str) -> int:
        total = 0
        try:
            async for _key in self._client.scan_iter(match=pattern):
                total += 1
        except _CACHE_ERRORS:
            return 0
        return total

    async def _stat(self, key: str) -> int:
        try:
            raw = await self._client.get(key)
        except _CACHE_ERRORS:
            return 0
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    async def _incr(self, key: str) -> None:
        try:
            await self._client.incr(key)
        except _CACHE_ERRORS:
            pass

    async def stats(self) -> dict[str, Any]:
        """Monitoring snapshot: hit/miss counters, entry count, effective TTL."""
        hits = await self._stat(_STATS_HITS)
        misses = await self._stat(_STATS_MISSES)
        total = hits + misses
        return {
            "hits": hits,
            "misses": misses,
            "hit_rate": round(hits / total, 3) if total else None,
            "entries": await self._count(f"{_RESULT_PREFIX}*"),
            "ttl_seconds": await self.effective_ttl(),
        }

    async def invalidate_all(self) -> int:
        """Drop every cached report result (financial data changed)."""
        deleted = 0
        try:
            async for key in self._client.scan_iter(match=f"{_RESULT_PREFIX}*"):
                await self._client.delete(key)
                deleted += 1
        except _CACHE_ERRORS:
            log.warning("report_cache_invalidation_failed")
            return deleted
        if deleted:
            log.info("report_cache_invalidated", entries=deleted)
        return deleted

    async def get_or_load(
        self,
        *,
        company_id: str,
        report_name: str,
        filters: Mapping[str, Any],
        loader: Callable[[], Awaitable[T]],
        domain: str | None = None,
    ) -> tuple[T, bool]:
        """Return a cached result, or load and cache a new result.

        A Redis failure is treated as a cache miss. Reporting remains available
        when the optional performance layer is unavailable.
        """
        key = build_report_cache_key(
            company_id=company_id,
            report_name=report_name,
            filters=filters,
            domain=domain,
        )

        try:
            cached = await self._client.get(key)
            if cached is not None:
                serialized = cached.decode("utf-8") if isinstance(cached, bytes) else cached
                await self._incr(_STATS_HITS)
                return json.loads(serialized), True
        except (json.JSONDecodeError, *_CACHE_ERRORS):
            log.warning("report_cache_read_failed")

        await self._incr(_STATS_MISSES)
        result = await loader()
        try:
            await self._client.set(key, json.dumps(result), ex=await self.effective_ttl())
        except (TypeError, *_CACHE_ERRORS):
            log.warning("report_cache_write_failed")
        return result, False


@lru_cache
def get_redis_client() -> Redis:
    """One shared async Redis client: its connection pool is reused process-wide.

    Short socket timeouts keep the fallback path fast when Redis is down.
    """
    settings = get_settings()
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=2,
        health_check_interval=30,
        max_connections=50,
    )


def create_report_cache() -> ReportCache:
    """Create the process-level cache adapter from the configured Redis URL."""
    settings = get_settings()
    return ReportCache(get_redis_client(), ttl_seconds=settings.report_cache_ttl_seconds)
