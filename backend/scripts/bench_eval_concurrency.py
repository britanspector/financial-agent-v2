"""Reproducible 30-case benchmark for Scenario 2: serial vs bounded-concurrency speedup, async submit RT, and failed-only rerun savings."""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from scripts._benchmark_temp import benchmark_directory

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, Base, EvalCaseResult, EvalRun
from app.db.session import get_session
from app.eval import worker as worker_mod
from app.eval.worker import EvalRunWorker
from app.main import app

ADMIN_PASSWORD = secrets.token_urlsafe(12)


async def run_benchmark() -> None:
    with benchmark_directory() as temp_dir:
        await _run_benchmark(temp_dir / "benchmark.db")


async def _run_benchmark(tmp_db: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_db}", connect_args={"timeout": 30})
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    coord = CoordinationStore(redis_url=os.getenv("BENCH_REDIS_URL", ""))
    eval_worker = EvalRunWorker()
    real_eval = worker_mod.evaluate_single_case
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            session.add(AppUser(username="admin1", password_hash=hash_password(ADMIN_PASSWORD), role="admin", allowed_client_ids=[]))
            await session.commit()

        backend_kind = await coord.startup()
        app.state.session_factory = factory
        app.state.coordination = coord
        app.state.eval_worker = eval_worker

        async def override_session():
            async with factory() as s:
                yield s

        app.dependency_overrides[get_session] = override_session

        simulated_case_ms = 120  # simulates real network+LLM latency scaled down for fast benchmark
        in_flight = 0
        peak_in_flight = 0
        call_counter = 0

        async def paced_eval(session, **kwargs):
            nonlocal in_flight, peak_in_flight, call_counter
            call_counter += 1
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            try:
                await asyncio.sleep(simulated_case_ms / 1000.0)
                return await real_eval(session, **kwargs)
            finally:
                in_flight -= 1

        worker_mod.evaluate_single_case = paced_eval  # type: ignore[assignment]

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client:
            token = (await client.post("/api/auth/login", json={"username": "admin1", "password": ADMIN_PASSWORD})).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            # 1) Serial baseline (concurrency=1, 30 cases)
            peak_in_flight = 0
            t0 = time.perf_counter()
            r1 = await client.post(
                "/api/evals/runs",
                headers=headers,
                json={"name": "Bench Serial x1", "version_tag": "v2-full-agent", "mode": "offline_replay", "limit": 30, "concurrency": 1, "async_execution": True},
            )
            submit_ms_1 = (time.perf_counter() - t0) * 1000
            await eval_worker.wait_for(r1.json()["id"], timeout=60.0)
            serial_total_ms = (time.perf_counter() - t0) * 1000

            # 2) Bounded concurrency=4 (30 cases)
            peak_in_flight = 0
            t0 = time.perf_counter()
            r4 = await client.post(
                "/api/evals/runs",
                headers=headers,
                json={"name": "Bench Concurrent x4", "version_tag": "v2-full-agent", "mode": "offline_replay", "limit": 30, "concurrency": 4, "async_execution": True},
            )
            submit_ms_4 = (time.perf_counter() - t0) * 1000
            await eval_worker.wait_for(r4.json()["id"], timeout=60.0)
            conc4_total_ms = (time.perf_counter() - t0) * 1000
            peak4 = peak_in_flight

            # 3) Failed-only rerun (simulate 4 BadCases out of 30 -> only re-run 4!)
            parent_id = r4.json()["id"]
            async with factory() as s:
                rows = list((await s.execute(select(EvalCaseResult).where(EvalCaseResult.run_id == parent_id).order_by(EvalCaseResult.id))).scalars())
                for row in rows[:4]:
                    row.overall_pass = False
                parent = await s.get(EvalRun, parent_id)
                assert parent is not None
                parent.failed_cases = 4
                await s.commit()

            call_counter = 0
            t0 = time.perf_counter()
            r_rerun = await client.post(
                f"/api/evals/runs/{parent_id}/rerun-failed",
                headers=headers,
                json={"concurrency": 4, "async_execution": True},
            )
            await eval_worker.wait_for(r_rerun.json()["id"], timeout=60.0)
            rerun_ms = (time.perf_counter() - t0) * 1000
            rerun_calls = call_counter

            speedup = serial_total_ms / conc4_total_ms
            token_savings_pct = (1 - rerun_calls / 30) * 100

            print("=== Scenario 2 Eval Platform Concurrency & Rerun Benchmark (30 Cases) ===")
            print(f"Coordination backend     : {backend_kind}")
            print(f"1. Async submit RT       : x1={submit_ms_1:.1f}ms, x4={submit_ms_4:.1f}ms (eliminates 504 timeout!)")
            print(f"2. Serial x1 total time  : {serial_total_ms:.1f}ms (30 cases @ {simulated_case_ms}ms/case)")
            print(f"3. Bounded x4 total time : {conc4_total_ms:.1f}ms (peak_in_flight={peak4} <= 4, speedup={speedup:.2f}x)")
            print(f"4. Failed-only rerun     : executed {rerun_calls}/30 cases in {rerun_ms:.1f}ms (saved {token_savings_pct:.1f}% LLM calls/tokens!)")
    finally:
        worker_mod.evaluate_single_case = real_eval
        await eval_worker.shutdown()
        await coord.shutdown()
        app.dependency_overrides.clear()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_benchmark())
