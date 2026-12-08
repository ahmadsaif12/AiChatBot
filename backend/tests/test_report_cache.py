from __future__ import annotations

import fnmatch
from typing import Any

import pytest

from app.services.report_cache import ReportCache, build_report_cache_key


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expirations: dict[str, int] = {}

    async def get(self, name: str) -> str | None:
        return self.values.get(name)

    async def set(self, name: str, value: str, *, ex: int) -> None:
        self.values[name] = value
        self.expirations[name] = ex

    async def incr(self, name: str) -> int:
        value = int(self.values.get(name, "0")) + 1
        self.values[name] = str(value)
        return value

    async def delete(self, *names: str) -> int:
        removed = 0
        for name in names:
            removed += 1 if self.values.pop(name, None) is not None else 0
            self.expirations.pop(name, None)
        return removed

    async def scan_iter(self, match: str):
        for name in list(self.values):
            if fnmatch.fnmatch(name, match):
                yield name


@pytest.mark.asyncio
async def test_reuses_cached_result_for_the_same_company_report_and_filters() -> None:
    redis = FakeRedis()
    cache = ReportCache(redis, ttl_seconds=300)
    calls = 0

    async def load_report() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"rows": [{"date": "2026-12-07", "sales": "100.00"}]}

    first_result, first_was_cached = await cache.get_or_load(
        company_id="company-a",
        report_name="monthly-sales",
        filters={"month": "2026-12"},
        loader=load_report,
    )
    second_result, second_was_cached = await cache.get_or_load(
        company_id="company-a",
        report_name="monthly-sales",
        filters={"month": "2026-12"},
        loader=load_report,
    )

    assert first_result == second_result
    assert first_was_cached is False
    assert second_was_cached is True
    assert calls == 1
    assert redis.expirations[next(iter(redis.expirations))] == 300


@pytest.mark.asyncio
async def test_domain_isolation_and_invalidation() -> None:
    redis = FakeRedis()
    cache = ReportCache(redis, ttl_seconds=60)
    calls: list[str] = []

    def loader(value: str):
        async def load() -> dict[str, str]:
            calls.append(value)
            return {"value": value}

        return load

    finance, _ = await cache.get_or_load(
        company_id="company-a",
        report_name="summary",
        filters={},
        loader=loader("finance"),
        domain="finance",
    )
    sales, _ = await cache.get_or_load(
        company_id="company-a",
        report_name="summary",
        filters={},
        loader=loader("sales"),
        domain="sales",
    )

    assert finance != sales  # same company/report, different MCP domain
    again, cached = await cache.get_or_load(
        company_id="company-a",
        report_name="summary",
        filters={},
        loader=loader("finance"),
        domain="finance",
    )
    assert cached is True
    assert again == finance
    assert len(calls) == 2

    assert await cache.invalidate_all() == 2
    assert (await cache.stats())["entries"] == 0


@pytest.mark.asyncio
async def test_stats_and_runtime_ttl_override() -> None:
    redis = FakeRedis()
    cache = ReportCache(redis, ttl_seconds=60)

    async def load() -> dict[str, bool]:
        return {"ok": True}

    await cache.get_or_load(company_id="c", report_name="r", filters={}, loader=load)
    await cache.get_or_load(company_id="c", report_name="r", filters={}, loader=load)

    stats = await cache.stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["hit_rate"] == 0.5
    assert stats["ttl_seconds"] == 60

    assert await cache.set_ttl_override(120) == 120
    assert await cache.effective_ttl() == 120
    assert await cache.set_ttl_override(None) == 60


def test_cache_keys_are_stable_per_filter_set_and_scoped_to_a_company() -> None:
    first = build_report_cache_key(
        company_id="company-a",
        report_name="monthly-sales",
        filters={"month": "2026-12", "branch": "main"},
    )
    reordered_filters = build_report_cache_key(
        company_id="company-a",
        report_name="monthly-sales",
        filters={"branch": "main", "month": "2026-12"},
    )
    other_company = build_report_cache_key(
        company_id="company-b",
        report_name="monthly-sales",
        filters={"branch": "main", "month": "2026-12"},
    )
    other_domain = build_report_cache_key(
        company_id="company-a",
        report_name="monthly-sales",
        filters={"branch": "main", "month": "2026-12"},
        domain="finance",
    )

    assert first == reordered_filters
    assert first != other_company
    assert first != other_domain
    assert "company-a" not in first
