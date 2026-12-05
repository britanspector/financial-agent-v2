"""Scenario 2 tests: async eval submission, Semaphore concurrency gate, per-case fault isolation, cancel, failed-only rerun, and SSE events."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, Base, EvalCaseResult, EvalRun
from app.db.session import get_session
from app.eval.worker import EvalRunWorker
from app.main import app


async def _login(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
async def s2_env():
    tmp_db = Path(tempfile.gettempdir()) / f"finagent_s2_test_{os.getpid()}_{time.time_ns()}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_db}", connect_args={"timeout": 30})
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all([
            AppUser(username="admin1", password_hash=hash_password("Admin123!"), role="admin", allowed_client_ids=[]),
            AppUser(username="compliance1", password_hash=hash_password("Compliance123!"), role="compliance", allowed_client_ids=[]),
        ])
        await session.commit()

    coord = CoordinationStore(redis_url="")
    eval_worker = EvalRunWorker()
    prev = (app.state.session_factory, app.state.coordination, app.state.eval_worker)
    app.state.session_factory = factory
    app.state.coordination = coord
    app.state.eval_worker = eval_worker

    async def override_session():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            admin = await _login(client, "admin1", "Admin123!")
            yield client, admin, eval_worker, factory
    finally:
        await eval_worker.shutdown()
        app.state.session_factory, app.state.coordination, app.state.eval_worker = prev
        app.dependency_overrides.clear()
        await engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            Path(f"{tmp_db}{suffix}").unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_async_eval_bounded_concurrency_and_fault_isolation(s2_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, admin, eval_worker, _factory = s2_env
    from app.eval import worker as worker_mod

    active = 0
    max_active = 0
    real_eval = worker_mod.evaluate_single_case

    async def instrumented_eval(session, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.04)
            if kwargs["case"]["case_id"] == "M5-SM-002":
                raise RuntimeError("Simulated single-case network failure")
            return await real_eval(session, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(worker_mod, "evaluate_single_case", instrumented_eval)

    t0 = time.perf_counter()
    resp = await client.post(
        "/api/evals/runs",
        headers=admin,
        json={
            "name": "S2 异步并发与容错测试",
            "version_tag": "v2-full-agent",
            "mode": "offline_replay",
            "limit": 8,
            "concurrency": 3,
            "async_execution": True,
        },
    )
    submit_ms = (time.perf_counter() - t0) * 1000
    assert resp.status_code == 200
    created = resp.json()
    assert created["status"] == "queued"
    assert created["total_cases"] == 8
    assert created["concurrency"] == 3
    assert submit_ms < 500

    await eval_worker.wait_for(created["id"], timeout=15.0)

    detail = (await client.get(f"/api/evals/runs/{created['id']}", headers=admin)).json()
    assert detail["status"] == "completed"
    assert detail["completed_cases"] == 8
    assert detail["failed_cases"] == 1
    assert 1 < max_active <= 3  # Semaphore strictly enforced <= 3 while actually running in parallel!
    err_case = next(c for c in detail["cases"] if c["case_id"] == "M5-SM-002")
    assert err_case["overall_pass"] is False
    assert "Simulated single-case network failure" in err_case["judge_reason"]

    # SSE endpoint immediately serves terminal snapshot for completed runs.
    sse = await client.get(f"/api/evals/runs/{created['id']}/events", headers=admin)
    assert sse.status_code == 200
    assert "completed" in sse.text


@pytest.mark.asyncio
async def test_failed_only_rerun_reuses_passed_cases_and_saves_calls(s2_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, admin, eval_worker, _factory = s2_env
    from app.eval import worker as worker_mod

    real_eval = worker_mod.evaluate_single_case
    executed_ids: list[str] = []

    async def tracking_eval(session, **kwargs):
        executed_ids.append(kwargs["case"]["case_id"])
        return await real_eval(session, **kwargs)

    monkeypatch.setattr(worker_mod, "evaluate_single_case", tracking_eval)

    # Create a parent run with 6 cases where 2 are marked failed (simulating BadCases before fix).
    parent_resp = await client.post(
        "/api/evals/runs",
        headers=admin,
        json={"name": "Parent Run", "version_tag": "v2-full-agent", "mode": "offline_replay", "limit": 6, "async_execution": False},
    )
    assert parent_resp.status_code == 200
    parent = parent_resp.json()
    parent_id = parent["id"]

    # Mark 2 cases in DB as failed so rerun-failed should only execute those 2.
    async with _factory() as session:
        rows = list((await session.execute(
            __import__("sqlalchemy").select(EvalCaseResult).where(EvalCaseResult.run_id == parent_id).order_by(EvalCaseResult.id)
        )).scalars())
        target_ids = {rows[0].case_id, rows[1].case_id}
        rows[0].overall_pass = False
        rows[1].overall_pass = False
        parent_row = await session.get(EvalRun, parent_id)
        assert parent_row is not None
        parent_row.failed_cases = 2
        parent_row.overall_pass_rate = 4 / 6
        await session.commit()

    executed_ids.clear()
    child_resp = await client.post(
        f"/api/evals/runs/{parent_id}/rerun-failed",
        headers=admin,
        json={"concurrency": 2, "async_execution": True},
    )
    assert child_resp.status_code == 200
    child = child_resp.json()
    assert child["parent_run_id"] == parent_id
    assert child["total_cases"] == 6
    assert child["completed_cases"] == 4  # 4 passed cases immediately cloned free of charge!

    await eval_worker.wait_for(child["id"], timeout=15.0)
    assert set(executed_ids) == target_ids  # Only the 2 failed cases were re-executed!

    final_child = (await client.get(f"/api/evals/runs/{child['id']}", headers=admin)).json()
    assert final_child["status"] == "completed"
    assert final_child["completed_cases"] == 6
    assert final_child["failed_cases"] == 0
    assert final_child["overall_pass_rate"] == 1.0

    # Rerun on a 100%-passing run is rejected cleanly with 409.
    no_fail = await client.post(f"/api/evals/runs/{child['id']}/rerun-failed", headers=admin, json={})
    assert no_fail.status_code == 409


@pytest.mark.asyncio
async def test_eval_cancel_stops_remaining_cases_and_preserves_completed(s2_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, admin, eval_worker, _factory = s2_env
    from app.eval import worker as worker_mod

    real_eval = worker_mod.evaluate_single_case

    async def slow_eval(session, **kwargs):
        await asyncio.sleep(0.08)
        return await real_eval(session, **kwargs)

    monkeypatch.setattr(worker_mod, "evaluate_single_case", slow_eval)

    created = (await client.post(
        "/api/evals/runs",
        headers=admin,
        json={"name": "Cancel Test", "version_tag": "v2-full-agent", "mode": "offline_replay", "limit": 10, "concurrency": 1, "async_execution": True},
    )).json()
    await asyncio.sleep(0.15)  # let 1-2 cases finish
    cancelled = await client.post(f"/api/evals/runs/{created['id']}/cancel", headers=admin)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    await eval_worker.wait_for(created["id"], timeout=10.0)
    detail = (await client.get(f"/api/evals/runs/{created['id']}", headers=admin)).json()
    assert detail["status"] == "cancelled"
    assert 1 <= detail["completed_cases"] < 10
    assert len(detail["cases"]) == detail["completed_cases"]
