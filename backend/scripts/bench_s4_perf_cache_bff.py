"""Run the four Scenario 4 measurements offline and emit a JSON report."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import sqlite3
import statistics
import sys
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from time import perf_counter

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import FIN_MODELS, AppUser, ApprovalRequest, AuditLog, Base, ChatSession
from app.db.session import get_session
from app.main import app
from app.services.cache_service import SingleflightCache
from app.services.policy_service import PolicyService
from scripts._benchmark_temp import benchmark_directory


def ms_since(start: float) -> float:
    return (perf_counter() - start) * 1000


def percentiles(samples: list[float]) -> dict[str, float]:
    return {"p50_ms": statistics.median(samples), "p95_ms": sorted(samples)[math.ceil(len(samples) * 0.95) - 1]}


def reduction(before: float, after: float) -> float:
    return 100 * (1 - after / before)


def index_benchmark(path: Path) -> dict:
    query = """SELECT maintenance_margin_ratio FROM fin_margin_daily
               WHERE user_id = ? AND trade_date >= ? AND trade_date <= ?"""
    dates = [(date(2025, 1, 1) + timedelta(days=day)).isoformat() for day in range(240)]
    params = [(f"client-{(i * 37) % 500}", dates[i], dates[i + 29]) for i in range(50)]

    def measure(db):
        plan = [row[-1] for row in db.execute(f"EXPLAIN QUERY PLAN {query}", params[0])]
        samples = []
        for criteria in params:
            start = perf_counter()
            rows = db.execute(query, criteria).fetchall()
            samples.append(ms_since(start))
            assert len(rows) == 30
        return {"query_plan": plan, **percentiles(samples)}

    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE fin_margin_daily (user_id TEXT, trade_date TEXT, maintenance_margin_ratio REAL)")
        db.executemany(
            "INSERT INTO fin_margin_daily VALUES (?, ?, ?)",
            ((f"client-{client}", day, 1.0 + (client % 100) / 100) for client in range(500) for day in dates),
        )
        db.commit()
        before = measure(db)
        db.execute("CREATE INDEX idx_fin_margin_daily_user_trade_date ON fin_margin_daily (user_id, trade_date)")
        after = measure(db)
    assert "idx_fin_margin_daily_user_trade_date" in " ".join(after["query_plan"])
    return {
        "rows": 120_000, "queries_per_variant": len(params), "without_index": before, "with_index": after,
        "p50_speedup": before["p50_ms"] / after["p50_ms"], "p95_speedup": before["p95_ms"] / after["p95_ms"],
    }


async def cache_benchmark() -> dict:
    cache = SingleflightCache(CoordinationStore(redis_url=""))

    async def run(key: str, *, missing: bool, bypass: bool, concurrent: bool) -> dict:
        cache.reset_stats()

        async def load():
            await asyncio.sleep(0.025)
            return None if missing else {"total": 1}

        async def read():
            start = perf_counter()
            await cache.get_or_load(key, load, ttl_seconds=120, null_ttl_seconds=30, bypass_cache=bypass)
            return ms_since(start)

        start = perf_counter()
        samples = await asyncio.gather(*(read() for _ in range(50))) if concurrent else [await read() for _ in range(50)]
        return {"wall_ms": ms_since(start), **percentiles(samples), **cache.stats()}

    hot_baseline = await run("hot", missing=False, bypass=True, concurrent=True)
    hot = await run("hot", missing=False, bypass=False, concurrent=True)
    warm = await run("hot", missing=False, bypass=False, concurrent=False)
    missing_baseline = await run("missing", missing=True, bypass=True, concurrent=False)
    sentinel = await run("missing", missing=True, bypass=False, concurrent=False)
    assert (hot_baseline["db_loads"], hot["db_loads"], hot["singleflight_coalesced"]) == (50, 1, 49)
    assert (missing_baseline["db_loads"], sentinel["db_loads"], sentinel["null_hits"]) == (50, 1, 49)
    assert warm["hits"] == 50 and warm["db_loads"] == 0
    return {
        "hot_key": {
            "baseline": hot_baseline, "singleflight": hot, "warm": warm,
            "db_load_reduction_pct": reduction(hot_baseline["db_loads"], hot["db_loads"]),
        },
        "missing_client": {
            "baseline": missing_baseline, "null_sentinel": sentinel,
            "db_load_reduction_pct": reduction(missing_baseline["db_loads"], sentinel["db_loads"]),
        },
    }


async def aggregation_benchmark() -> dict:
    delays = {"sessions": 0.030, "approvals": 0.036, "policies": 0.043, "risk_summary": 0.055, "eval_summary": 0.050}

    async def stage(delay):
        start = perf_counter()
        await asyncio.sleep(delay)
        return ms_since(start)

    async def measure(parallel: bool):
        totals = []
        for _ in range(15):
            start = perf_counter()
            times = (
                await asyncio.gather(*(stage(delay) for delay in delays.values()))
                if parallel else [await stage(delay) for delay in delays.values()]
            )
            totals.append(ms_since(start))
        return {
            **percentiles(totals),
            "stage_timings_ms": {
                **dict(zip((f"{name}_ms" for name in delays), times)),
                "total_ms": totals[-1], "sum_of_stages_ms": sum(times),
            },
        }

    serial, parallel = await measure(False), await measure(True)
    return {
        "serial": serial, "parallel": parallel,
        "p95_reduction_pct": reduction(serial["p95_ms"], parallel["p95_ms"]),
    }


async def http_benchmark(path: Path) -> tuple[dict, dict]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = CoordinationStore(redis_url="")
    cache = SingleflightCache(store)
    service = PolicyService(store, cache)
    state = {"coordination": store, "client_cache": cache, "policy_service": service}
    previous = {key: getattr(app.state, key) for key in state}

    async def session_override():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    for key, value in state.items():
        setattr(app.state, key, value)

    try:
        password = secrets.token_urlsafe(12)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory.begin() as session:
            admin = AppUser(username="benchmark-admin", role="admin", password_hash=hash_password(password))
            session.add(admin)
            await session.flush()
            session.add_all([
                ChatSession(user_id=admin.id, title=f"Session {i}") for i in range(25)
            ] + [
                ApprovalRequest(requester_id=admin.id, scope="read:margin_account", reason="benchmark")
                for _ in range(20)
            ] + [
                FIN_MODELS["margin_daily"](user_id=f"client-{i}", trade_date="2026-01-01", maintenance_margin_ratio=1.4)
                for i in range(500)
            ])

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://benchmark") as client:
            auth = await client.post("/api/auth/login", json={"username": "benchmark-admin", "password": password})
            auth.raise_for_status()
            headers = {"Authorization": f"Bearer {auth.json()['access_token']}"}
            bootstrap_samples = []
            for _ in range(25):
                start = perf_counter()
                response = await client.get("/api/workbench/bootstrap", headers=headers)
                bootstrap_samples.append(ms_since(start))
                response.raise_for_status()
            sample = response.json()
            assert len(sample["sessions"]) == 25 and sample["pending_approvals_count"] == 20
            real_http = {
                "requests": len(bootstrap_samples), **percentiles(bootstrap_samples),
                "stage_timings_ms": sample["stage_timings_ms"],
            }

            before = next(item for item in sample["policies"]["items"] if item["key"] == "margin_warning_ratio")
            start = perf_counter()
            changed = await client.put("/api/policies/margin_warning_ratio", headers=headers, json={"value": 1.65})
            updated_at = perf_counter()
            changed.raise_for_status()
            updated = changed.json()
            read = await client.get("/api/policies", headers=headers)
            propagation_ms = ms_since(updated_at)
            read.raise_for_status()
            reflected = next(item for item in read.json()["items"] if item["key"] == "margin_warning_ratio")

        async with factory() as session:
            audit_count = await session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.action == "update_policy", AuditLog.resource == "policy:margin_warning_ratio",
            ))
        assert updated == reflected and updated["version"] == before["version"] + 1
        assert reflected["value"] == 1.65 and audit_count == 1
        return real_http, {
            "put_ms": (updated_at - start) * 1000, "next_read_propagation_ms": propagation_ms,
            "old_version": before["version"], "version": updated["version"],
            "value": reflected["value"], "audit_log_count": audit_count,
        }
    finally:
        app.dependency_overrides.pop(get_session, None)
        for key, value in previous.items():
            setattr(app.state, key, value)
        await cache.shutdown()
        await engine.dispose()


async def main():
    with benchmark_directory() as directory:
        indexes = index_benchmark(directory / "index.db")
        caching = await cache_benchmark()
        aggregation = await aggregation_benchmark()
        aggregation["bootstrap_http"], policy = await http_benchmark(directory / "api.db")
    print(json.dumps({
        "composite_index": indexes,
        "cache_aside": caching,
        "parallel_bootstrap": aggregation,
        "policy_hot_reload": policy,
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
