import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import State

from app.agent.graph import AgentRuntime, FinancialAgentGraph, _runtime
from app.core.config import settings
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.core.security import hash_password
from app.db.models import (
    FIN_MODELS, AppUser, ApprovalRequest, AuditLog, Base, ChatSession, EvalCaseResult, EvalRun,
    PolicyConfig, RiskAlertTicket,
)
from app.db.session import get_session
from app.eval import runner, worker
from app.main import app
from app.services.cache_service import SingleflightCache
from app.services.policy_service import DEFAULT_POLICIES, PolicyService
from scripts._benchmark_temp import benchmark_directory


def test_migration_fresh_and_upgrade_from_0008(monkeypatch):
    backend = Path(__file__).resolve().parents[1]
    config = Config()
    config.set_main_option("script_location", str(backend / "alembic"))
    with benchmark_directory() as directory:
        url = f"sqlite:///{(directory / 'migration.db').as_posix()}"
        monkeypatch.setattr(settings, "database_sync_url", url)
        engine = sa.create_engine(url)

        def check_scenario_four():
            inspector = sa.inspect(engine)
            assert inspector.get_pk_constraint("policy_configs")["constrained_columns"] == ["key"]
            indexes = [
                (table.name, index) for table in Base.metadata.tables.values()
                for index in table.indexes if index.name.startswith("idx_")
            ]
            assert len(indexes) == 10
            for table, index in indexes:
                actual = {item["name"]: item["column_names"] for item in inspector.get_indexes(table)}
                assert actual[index.name] == [column.name for column in index.columns]

        try:
            command.upgrade(config, "head")
            check_scenario_four()
            command.downgrade(config, "0008_review_hardening")
            inspector = sa.inspect(engine)
            assert not inspector.has_table("policy_configs")
            assert not inspector.get_indexes("fin_margin_daily")
            with engine.begin() as connection:
                connection.execute(sa.text("INSERT INTO fin_margin_daily (user_id, trade_date) VALUES ('legacy', '2026-01-01')"))
            command.upgrade(config, "0009_s4_indexes_and_policy")
            check_scenario_four()
            with engine.connect() as connection:
                assert connection.scalar(sa.text("SELECT user_id FROM fin_margin_daily")) == "legacy"
        finally:
            engine.dispose()


async def test_singleflight_warm_read_and_cancelled_leader():
    cache = SingleflightCache(CoordinationStore(redis_url=""))
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"total": 1}

    async def read():
        return await cache.get_or_load("hot", load, ttl_seconds=120, null_ttl_seconds=30)

    leader = asyncio.create_task(read())
    await started.wait()
    waiters = [asyncio.create_task(read()) for _ in range(29)]
    try:
        async with asyncio.timeout(2):
            while cache.stats()["singleflight_coalesced"] != 29:
                await asyncio.sleep(0)
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
    finally:
        release.set()
        results = await asyncio.gather(*waiters)
    assert results == [({"total": 1}, "singleflight_hit")] * 29
    assert await read() == ({"total": 1}, "cache_hit")
    assert calls == cache.stats()["db_loads"] == 1


async def test_null_sentinel_ttl_jitter_and_invalidation(monkeypatch):
    store = CoordinationStore(redis_url="")
    cache = SingleflightCache(store)
    original_set = store.cache_set
    ttls = []

    async def track_set(key, value, *, ttl_seconds):
        ttls.append(ttl_seconds)
        await original_set(key, value, ttl_seconds=ttl_seconds)

    monkeypatch.setattr(store, "cache_set", track_set)

    async def load():
        return []

    for _ in range(10):
        await cache.get_or_load("client:missing", load, ttl_seconds=100, null_ttl_seconds=7, is_empty=lambda value: not value)
    assert cache.stats()["db_loads"] == 1
    assert cache.stats()["null_hits"] == 9
    assert ttls == [7]
    for index in range(40):
        await cache.get_or_load(f"client:{index}", load, ttl_seconds=100, null_ttl_seconds=7)
    assert all(85 <= ttl <= 115 for ttl in ttls[1:])
    assert len(set(ttls[1:])) > 1
    await cache.invalidate("client:1")
    assert await store.cache_get("client:1") == (False, None)
    assert await cache.invalidate_prefix("client:") == 40
    assert cache.stats()["invalidations"] == 41
    await store.cache_set("null", None, ttl_seconds=5)
    assert await store.cache_get("null") == (True, None)


async def test_redis_cache_failure_falls_back_to_loader_without_unlocking_coordination(monkeypatch):
    class UnavailableRedis:
        async def get(self, *args, **kwargs):
            raise ConnectionError()

        set = get

    store = CoordinationStore()
    monkeypatch.setattr(store, "_redis", UnavailableRedis())
    monkeypatch.setattr(store, "redis_url", "configured")
    cache = SingleflightCache(store)

    async def load():
        return 42

    assert await cache.get_or_load("hot", load, ttl_seconds=100, null_ttl_seconds=5) == (42, "db_load")
    with pytest.raises(CoordinationUnavailableError):
        await store.acquire_lock("mandatory")


@pytest.fixture
async def api(monkeypatch):
    with benchmark_directory() as directory:
        engine = create_async_engine(f"sqlite+aiosqlite:///{(directory / 'scenario.db').as_posix()}")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        store = CoordinationStore(redis_url="")
        cache = SingleflightCache(store)
        policies = PolicyService(store, cache)
        monkeypatch.setattr(app, "state", State({
            "coordination": store, "client_cache": cache, "policy_service": policies, "session_factory": factory,
        }))

        async def session_override():
            async with factory() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_session, session_override)
        password = secrets.token_urlsafe(12)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with factory.begin() as session:
                session.add_all([
                    AppUser(username=role, role=role, password_hash=hash_password(password), allowed_client_ids=["client-a"])
                    for role in ("advisor", "compliance", "admin")
                ])
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                headers = {}
                for role in ("advisor", "compliance", "admin"):
                    response = await client.post("/api/auth/login", json={"username": role, "password": password})
                    response.raise_for_status()
                    headers[role] = {"Authorization": f"Bearer {response.json()['access_token']}"}
                yield client, headers, factory, store, cache
        finally:
            await cache.shutdown()
            await policies.shutdown()
            await engine.dispose()


async def test_policy_seed_update_audit_rbac_and_pubsub(api):
    client, headers, factory, store, _ = api
    peer = PolicyService(store)
    peer.start()
    await asyncio.sleep(0)
    try:
        response, _ = await asyncio.gather(client.get("/api/policies", headers=headers["advisor"]), peer_get(peer, factory))
        assert response.status_code == 200
        initial = response.json()
        assert initial["values"] == {key: spec.value for key, spec in DEFAULT_POLICIES.items()}
        assert all(item["version"] == 1 for item in initial["items"])
        key = "/api/policies/margin_warning_ratio"
        assert (await client.put(key, headers=headers["advisor"], json={"value": 1.6})).status_code == 403
        assert (await client.put("/api/policies/eval_max_concurrency", headers=headers["compliance"], json={"value": 5})).status_code == 403
        assert (await client.put(key, headers=headers["compliance"], json={"value": 1.30})).status_code == 422
        assert (await client.put(key, headers=headers["admin"], json={"value": "1.7"})).status_code == 422

        for version, (role, value) in enumerate((("compliance", 1.6), ("admin", 1.7)), start=2):
            response = await client.put(key, headers=headers[role], json={"value": value})
            assert response.status_code == 200
            item = response.json()
            assert (item["version"], item["value"], item["updated_by"]) == (version, value, role)
            assert not (await store.cache_get("policy:all"))[0]
            response = await client.get("/api/policies", headers=headers["advisor"])
            assert response.json()["values"]["margin_warning_ratio"] == value
            async with asyncio.timeout(2):
                while await peer_get(peer, factory) != value:
                    await asyncio.sleep(0.001)

        async with factory() as session:
            audits = (await session.scalars(sa.select(AuditLog).where(AuditLog.action == "update_policy").order_by(AuditLog.id))).all()
            assert [(row.resource, row.policy_decision, row.details["version"]) for row in audits] == [
                ("policy:margin_warning_ratio", "allow", 2), ("policy:margin_warning_ratio", "allow", 3),
            ]
    finally:
        await peer.shutdown()


async def peer_get(peer, factory):
    async with factory() as session:
        return await peer.get_value(session, "margin_warning_ratio")


async def test_cold_policy_read_uses_callers_only_connection():
    with benchmark_directory() as directory:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{(directory / 'one-connection.db').as_posix()}",
            pool_size=1, max_overflow=0, pool_timeout=0.2,
        )
        factory = async_sessionmaker(engine)
        policies = PolicyService(CoordinationStore(redis_url=""))
        try:
            async with engine.begin() as connection:
                await connection.run_sync(PolicyConfig.__table__.create)
            async with factory() as session:
                await session.execute(sa.text("SELECT 1"))
                assert await policies.get_map(session) == {key: spec.value for key, spec in DEFAULT_POLICIES.items()}
                await session.rollback()
                assert await session.scalar(sa.select(sa.func.count()).select_from(PolicyConfig)) == 0
        finally:
            await engine.dispose()


async def test_policy_reader_cannot_refill_cache_after_concurrent_update(api, monkeypatch):
    client, headers, factory, store, _ = api
    writer = app.state.policy_service
    reader = PolicyService(store)
    async with factory.begin() as session:
        await writer.get_all(session)

    read_finished, resume = asyncio.Event(), asyncio.Event()
    async with factory() as session:
        scalars = session.scalars

        async def pause_after_read(*args, **kwargs):
            rows = await scalars(*args, **kwargs)
            read_finished.set()
            await resume.wait()
            return rows

        monkeypatch.setattr(session, "scalars", pause_after_read)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            pending = group.create_task(reader.get_value(session, "margin_warning_ratio"))
            await read_finished.wait()
            response = await client.put(
                "/api/policies/margin_warning_ratio", headers=headers["admin"], json={"value": 1.6},
            )
            response.raise_for_status()
            assert await peer_get(writer, factory) == 1.6
            resume.set()
        assert pending.result() == 1.45

    assert await peer_get(reader, factory) == 1.6
    found, cached = await store.cache_get("policy:all")
    assert found
    assert cached["generation"] == await store.get_counter("policy:generation") == 1
    assert next(row["value"] for row in cached["items"] if row["key"] == "margin_warning_ratio") == 1.6


async def test_agent_policy_prompt_preserves_threshold_precision(api):
    client, headers, factory, _, _ = api
    for key, value in (
        ("margin_warning_ratio", 1.456), ("margin_liquidation_ratio", 1.321), ("concentration_warning_weight", 0.567),
    ):
        response = await client.put(f"/api/policies/{key}", headers=headers["admin"], json={"value": value})
        response.raise_for_status()

    graph = FinancialAgentGraph(policy_service=app.state.policy_service)
    async with factory() as session:
        actor = await session.scalar(sa.select(AppUser).where(AppUser.role == "admin"))
        token = _runtime.set(AgentRuntime(session=session, user=actor))
        try:
            prompt = await graph._margin_policy_note()
        finally:
            _runtime.reset(token)
    assert "margin_warning_ratio=1.456 (145.6%)" in prompt
    assert "margin_liquidation_ratio=1.321 (132.1%)" in prompt
    assert "concentration_warning_weight=0.567 (56.7%)" in prompt


async def test_bootstrap_scopes_and_client_cache_hot_reload(api):
    client, headers, factory, store, cache = api
    margin = FIN_MODELS["margin_daily"]
    async with factory.begin() as session:
        users = {row.role: row.id for row in (await session.scalars(sa.select(AppUser))).all()}
        now = datetime.now(timezone.utc)
        session.add_all([
            ChatSession(user_id=user_id, title=role) for role, user_id in users.items()
        ] + [
            ApprovalRequest(requester_id=users[role], scope="read:margin_account", reason="test", status="pending")
            for role in ("advisor", "compliance", "compliance", "admin", "admin", "admin")
        ] + [
            RiskAlertTicket(ticket_no=client_id, client_id=client_id, alert_type="margin_warning", severity="high",
                            title="Risk", detail="Margin risk", created_by_user_id=users["admin"], status=status)
            for client_id, status in (("client-a", "open"), ("client-b", "open"), ("client-c", "closed"))
        ] + [
            margin(user_id=user_id, trade_date=trade_date, maintenance_margin_ratio=ratio)
            for user_id, trade_date, ratio in (
                ("client-a", "2026-01-01", 1.01), ("client-a", "2026-01-02", 1.50),
                ("client-b", "2026-01-02", 1.20),
            )
        ] + [
            EvalRun(name=f"Run {index}", version_tag="v2-full-agent", mode="offline_replay", rubric_version="v1",
                    rubric_sha256="rubric", created_at=now + timedelta(seconds=index))
            for index in range(4)
        ])

    for role in ("advisor", "compliance", "admin"):
        response = await client.get("/api/workbench/bootstrap", headers=headers[role])
        assert response.status_code == 200
        data = response.json()
        assert [row["title"] for row in data["sessions"]] == [role]
        assert data["pending_approvals_count"] == (1 if role == "advisor" else 6)
        assert len(data["pending_approvals"]) == (1 if role == "advisor" else 5)
        assert data["risk_summary"]["open_risk_alert_tickets_count"] == (1 if role == "advisor" else 2)
        assert data["risk_summary"]["clients_below_margin_warning_count"] == (0 if role == "advisor" else 1)
        assert [row["name"] for row in data["eval_summary"]] == (["Run 3", "Run 2", "Run 1"] if role == "admin" else [])
        assert data["policies"]["values"]["margin_warning_ratio"] == 1.45
        assert data["runtime_stats"] == {"coordination_backend": "memory", "cache": cache.stats()}
        timings = data["stage_timings_ms"]
        stages = [timings[f"{key}_ms"] for key in ("sessions", "approvals", "policies", "risk_summary", "eval_summary")]
        assert timings["sum_of_stages_ms"] == pytest.approx(sum(stages))
        assert timings["total_ms"] >= max(stages) > 0

    updated = await client.put("/api/policies/margin_warning_ratio", headers=headers["compliance"], json={"value": 1.6})
    updated.raise_for_status()
    response = await client.get("/api/workbench/bootstrap", headers=headers["advisor"])
    assert response.json()["risk_summary"]["clients_below_margin_warning_count"] == 1

    margin_path = "/api/clients/client-a/margin"
    assert (await client.get(margin_path, headers=headers["advisor"])).json()["total"] == 2
    assert (await client.get(margin_path, headers=headers["advisor"], params={"start_date": "2026-01-02", "limit": 1})).json()["total"] == 1
    assert (await client.get(margin_path, headers=headers["advisor"])).json()["total"] == 2
    missing_path = "/api/clients/missing/context"
    for _ in range(10):
        assert (await client.get(missing_path, headers=headers["admin"])).json() == {"client_id": "missing", "records": [], "total": 0}
    assert cache.stats()["db_loads"] == 3
    assert cache.stats()["hits"] == 1
    assert cache.stats()["null_hits"] == 9
    assert (await client.put("/api/policies/client_null_cache_ttl_seconds", headers=headers["admin"], json={"value": 5})).status_code == 200
    assert cache.stats()["invalidations"] == 3

    ttls = []
    original_set = store.cache_set

    async def track_set(key, value, *, ttl_seconds):
        if key.startswith("client-data:"):
            ttls.append(ttl_seconds)
        await original_set(key, value, ttl_seconds=ttl_seconds)

    store.cache_set = track_set
    assert (await client.get(missing_path, headers=headers["admin"])).status_code == 200
    assert ttls == [5]
    assert (await client.get("/api/health/runtime")).json()["client_cache"] == cache.stats()
    assert (await client.get("/api/health")).json() == {"status": "ok"}


async def test_bootstrap_counts_latest_concentration_and_lists_older_sessions(api):
    client, headers, factory, _, _ = api
    position = FIN_MODELS["stock_position"]
    async with factory.begin() as session:
        advisor = await session.scalar(sa.select(AppUser).where(AppUser.role == "advisor"))
        now = datetime.now(timezone.utc)
        session.add_all([
            ChatSession(user_id=advisor.id, title=str(index), updated_at=now + timedelta(seconds=index))
            for index in range(51)
        ])
        session.add_all([
            position(user_id=client_id, snapshot_date=snapshot, weight=weight)
            for client_id, snapshot, weight in (
                ("client-a", "2026-01-01", 0.9), ("client-a", "2026-01-02", 0.4),
                ("client-a", "2026-01-02", 0.4), ("client-b", "2026-01-02", 0.7),
            )
        ])

    async def bootstrap(role):
        response = await client.get("/api/workbench/bootstrap", headers=headers[role])
        response.raise_for_status()
        return response.json()

    initial = await bootstrap("advisor")
    sessions = await client.get("/api/sessions", headers=headers["advisor"])
    sessions.raise_for_status()
    assert initial["sessions"] == sessions.json()
    assert len(initial["sessions"]) == 51
    assert initial["risk_summary"]["high_concentration_clients"] == 0
    assert (await bootstrap("admin"))["risk_summary"]["high_concentration_clients"] == 1
    updated = await client.put(
        "/api/policies/concentration_warning_weight", headers=headers["compliance"], json={"value": 0.4},
    )
    updated.raise_for_status()
    assert (await bootstrap("advisor"))["risk_summary"]["high_concentration_clients"] == 1
    assert (await bootstrap("admin"))["risk_summary"]["high_concentration_clients"] == 2


async def test_async_eval_uses_live_concurrency_default_and_respects_explicit_value(api):
    client, headers, _, _, _ = api
    enqueued = []

    class Worker:
        def enqueue(self, run_id, cases, *, concurrency, **kwargs):
            enqueued.append(concurrency)

    app.state.eval_worker = Worker()
    auth = headers["admin"]
    updated = await client.put("/api/policies/eval_max_concurrency", headers=auth, json={"value": 12})
    updated.raise_for_status()
    payload = {"name": "Scenario 4", "version_tag": "v2-full-agent", "limit": 1, "async_execution": True}
    default_run = await client.post("/api/evals/runs", headers=auth, json=payload)
    default_run.raise_for_status()
    specified_run = await client.post("/api/evals/runs", headers=auth, json={**payload, "concurrency": 16})
    specified_run.raise_for_status()
    assert enqueued == [12, 16]
    assert default_run.json()["concurrency"] == 12
    assert specified_run.json()["concurrency"] == 16
    sync_run = await client.post("/api/evals/runs", headers=auth, json={**payload, "async_execution": False})
    sync_run.raise_for_status()
    assert sync_run.json()["concurrency"] == 12


async def test_eval_red_gate_reads_live_policy_in_sync_worker_and_attribution(api, monkeypatch):
    client, headers, factory, _, _ = api
    auth = headers["admin"]
    cases = runner.select_eval_cases(mode="offline_replay", limit=2)
    red_grades = {cases[0]["case_id"]: "1", cases[1]["case_id"]: "0"}

    async def evaluate(session, *, run_id, case, **kwargs):
        grade = red_grades[case["case_id"]]
        return EvalCaseResult(
            run_id=run_id, case_id=case["case_id"], domain=case["domain"],
            query=case["query"], query_timestamp=case["query_timestamp"], role=case["role"],
            agent_answer="", expected_route=case["expected_route"], actual_route=case["expected_route"],
            layers_json={"RED": grade}, overall_pass=grade == "1",
        )

    monkeypatch.setattr(runner, "evaluate_single_case", evaluate)
    monkeypatch.setattr(worker, "evaluate_single_case", evaluate)
    eval_worker = worker.EvalRunWorker()
    app.state.eval_worker = eval_worker
    payload = {"name": "RED gate", "version_tag": "v2-full-agent", "limit": 2}

    async def check_gate(run_id, threshold, passed):
        async with factory() as session:
            run = await session.get(EvalRun, run_id)
            assert run.status == "completed"
            assert run.metrics_json["red_gate_min_rate"] == threshold
            assert run.metrics_json["red_gate_passed"] is passed
            assert run.metrics_json["selected_case_ids"] == list(red_grades)

    sync = await client.post("/api/evals/runs", headers=auth, json=payload)
    sync.raise_for_status()
    run = sync.json()
    await check_gate(run["id"], 1.0, False)
    updated = await client.put("/api/policies/eval_red_gate_min_rate", headers=auth, json={"value": 0.5})
    updated.raise_for_status()
    attribution = await client.patch(
        f"/api/evals/cases/{run['cases'][0]['id']}/attribution", headers=auth, json={"human_overall_pass": True},
    )
    attribution.raise_for_status()
    assert attribution.json()["run"]["metrics_json"]["red_gate_passed"] is True
    await check_gate(run["id"], 0.5, True)

    try:
        queued = await client.post("/api/evals/runs", headers=auth, json={**payload, "async_execution": True})
        queued.raise_for_status()
        run_id = queued.json()["id"]
        await eval_worker.wait_for(run_id, timeout=5)
        await check_gate(run_id, 0.5, True)
    finally:
        await eval_worker.shutdown()

    for case_id in red_grades:
        red_grades[case_id] = "N/A"
    no_red = await client.post("/api/evals/runs", headers=auth, json=payload)
    no_red.raise_for_status()
    assert no_red.json()["funnel_metrics_json"]["RED"]["pass_rate"] is None
    await check_gate(no_red.json()["id"], 0.5, True)
