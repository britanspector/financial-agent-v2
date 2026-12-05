"""Scenario 1 tests: 50-way concurrent approval race, idempotency replay, async decoupling, compensation retry, Lua lock safety, and unique ticket guard."""

from __future__ import annotations

import asyncio
import secrets
import time
from copy import deepcopy
from unittest.mock import AsyncMock
from collections import deque

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMUsage, StreamChunk
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.core.security import hash_password
from app.db.models import AppUser, ApprovalRequest, Base, FIN_MODELS, RiskAlertTicket
from app.db.session import get_session
from app.main import app
from app.services.approval_worker import ApprovalResumeWorker
from app.services.knowledge import Evidence, SearchResponse

ADVISOR_PASSWORD = secrets.token_urlsafe(12)
COMPLIANCE_PASSWORD = secrets.token_urlsafe(12)


class SlowOrFlakyLLM:
    def __init__(self, *, stream_delay_s: float = 0.0, fail_stream_times: int = 0) -> None:
        self.responses = deque()
        self.answer = "风险预警工单已创建 [E1]。"
        self.stream_delay_s = stream_delay_s
        self.fail_stream_times = fail_stream_times
        self.stream_calls = 0

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        if self.responses:
            return self.responses.popleft(), LLMUsage(prompt_tokens=2, completion_tokens=1)
        return {"decision": "SUFFICIENT", "reason": "ok", "missing_evidence": []}, LLMUsage(prompt_tokens=2, completion_tokens=1)

    async def chat_stream(self, messages, *, model, temperature=0.2):
        self.stream_calls += 1
        if self.stream_delay_s > 0:
            await asyncio.sleep(self.stream_delay_s)
        if self.stream_calls <= self.fail_stream_times:
            raise TimeoutError("Simulated upstream LLM timeout during resume")
        yield StreamChunk(delta=self.answer)
        yield StreamChunk(usage=LLMUsage(prompt_tokens=3, completion_tokens=2), done=True)


class FakeKnowledge:
    async def asearch(self, query, top_k=5, source_type=None, mode="auto"):
        return SearchResponse(
            results=[
                Evidence(
                    id="doc::0",
                    chunk_id="doc::0",
                    document_id="doc",
                    source_type="faq",
                    title="规则",
                    content=query,
                )
            ],
            mode="bm25",
            retrieval_details={"bm25_hits": []},
        )


async def _login(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _build_env(*, stream_delay_s: float = 0.0, fail_stream_times: int = 0):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all([
            AppUser(username="advisor1", password_hash=hash_password(ADVISOR_PASSWORD), role="advisor", allowed_client_ids=["syn-user-0001"]),
            AppUser(username="compliance1", password_hash=hash_password(COMPLIANCE_PASSWORD), role="compliance", allowed_client_ids=[]),
            AppUser(username="compliance2", password_hash=hash_password(COMPLIANCE_PASSWORD), role="compliance", allowed_client_ids=[]),
            FIN_MODELS["users"](user_id="syn-user-0001", name_alias="Client01", risk_level="medium"),
        ])
        await session.commit()

    llm = SlowOrFlakyLLM(stream_delay_s=stream_delay_s, fail_stream_times=fail_stream_times)
    graph = FinancialAgentGraph(llm=llm, knowledge=FakeKnowledge(), checkpointer=MemorySaver())
    coord = CoordinationStore(redis_url="")
    worker = ApprovalResumeWorker()
    return engine, factory, llm, graph, coord, worker


async def _create_pending_risk_approval(
    client: AsyncClient, llm: SlowOrFlakyLLM, advisor_headers: dict[str, str], *, multi_task: bool = False,
) -> int:
    llm.responses.extend([
        {
            "extracted_entities": {"client_id": "syn-user-0001"},
            "decision": "execute",
            "tasks": [
                {
                    "task_id": "risk-ticket",
                    "tool_name": "create_risk_alert_ticket",
                    "arguments": {
                        "client_id": "syn-user-0001",
                        "alert_type": "margin_warning",
                        "severity": "high",
                        "title": "维持担保比例预警",
                        "detail": "触发两融预警阈值",
                    },
                    "dependencies": [],
                }
            ],
        },
        {"decision": "SUFFICIENT", "reason": "工单已创建", "missing_evidence": []},
    ])
    if multi_task:
        tasks = llm.responses[-2]["tasks"]
        second = deepcopy(tasks[0])
        second["task_id"] = "second-risk-ticket"
        second["arguments"]["detail"] = "Additional documented risk trigger"
        tasks.append(second)
    resp = await client.post("/api/chat", json={"message": "为 syn-user-0001 创建风险预警工单"}, headers=advisor_headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending_approval"
    return resp.json()["pending_approval"]["approval_id"]


@pytest.mark.asyncio
async def test_50_concurrent_approvals_zero_duplicate_tickets_and_fast_async_ack() -> None:
    engine, factory, llm, graph, coord, worker = await _build_env(stream_delay_s=0.25)
    prev = (app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker)
    app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker = graph, factory, coord, worker

    async def override_session():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            advisor = await _login(client, "advisor1", ADVISOR_PASSWORD)
            c1 = await _login(client, "compliance1", COMPLIANCE_PASSWORD)
            c2 = await _login(client, "compliance2", COMPLIANCE_PASSWORD)
            approval_id = await _create_pending_risk_approval(client, llm, advisor)

            # Fire 50 concurrent approval requests from two compliance officers without shared idempotency key.
            started = time.perf_counter()
            responses = await asyncio.gather(*[
                client.post(
                    f"/api/approvals/{approval_id}/decide",
                    json={"decision": "approved", "decision_note": f"concurrent-{i}"},
                    headers=c1 if i % 2 == 0 else c2,
                )
                for i in range(50)
            ])
            elapsed_ms = (time.perf_counter() - started) * 1000

            ok_responses = [r for r in responses if r.status_code == 200]
            conflict_responses = [r for r in responses if r.status_code == 409]
            assert len(ok_responses) == 1
            assert len(conflict_responses) == 49
            # Async decoupling: /decide returns queued immediately before the 250ms simulated LLM finishes.
            assert ok_responses[0].json()["execution_status"] == "queued"
            assert ok_responses[0].json()["accepted"] is True
            assert elapsed_ms < 2000

            await worker.wait_for(approval_id, timeout=10.0)

            latest = (await client.get(f"/api/approvals/{approval_id}", headers=c1)).json()
            assert latest["status"] == "approved"
            assert latest["execution_status"] == "completed"
            assert latest["version"] >= 3  # pending(1) -> queued(2) -> running(3) -> completed(4)

            tickets = (await client.get("/api/risk-tickets", headers=c1)).json()
            assert len(tickets) == 1
            assert tickets[0]["approval_request_id"] == approval_id
    finally:
        await worker.shutdown()
        app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker = prev
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_idempotency_key_replay_returns_same_decision_without_duplicate_execution() -> None:
    engine, factory, llm, graph, coord, worker = await _build_env()
    prev = (app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker)
    app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker = graph, factory, coord, worker

    async def override_session():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            advisor = await _login(client, "advisor1", ADVISOR_PASSWORD)
            c1 = await _login(client, "compliance1", COMPLIANCE_PASSWORD)
            approval_id = await _create_pending_risk_approval(client, llm, advisor)

            idem_headers = {**c1, "Idempotency-Key": "client-retry-uuid-001"}
            first = await client.post(
                f"/api/approvals/{approval_id}/decide",
                json={"decision": "approved", "decision_note": "弱网测试"},
                headers=idem_headers,
            )
            assert first.status_code == 200
            assert first.json()["idempotent_replay"] is False

            await worker.wait_for(approval_id, timeout=10.0)

            for _ in range(5):
                replay = await client.post(
                    f"/api/approvals/{approval_id}/decide",
                    json={"decision": "approved", "decision_note": "弱网测试"},
                    headers=idem_headers,
                )
                assert replay.status_code == 200
                assert replay.json()["idempotent_replay"] is True
                assert replay.json()["approval"]["status"] == "approved"

            assert llm.stream_calls == 1
            tickets = (await client.get("/api/risk-tickets", headers=c1)).json()
            assert len(tickets) == 1
    finally:
        await worker.shutdown()
        app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker = prev
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_failure_injection_preserves_approval_and_compensation_retry_succeeds() -> None:
    engine, factory, llm, graph, coord, worker = await _build_env(fail_stream_times=1)
    prev = (app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker)
    app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker = graph, factory, coord, worker

    async def override_session():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            advisor = await _login(client, "advisor1", ADVISOR_PASSWORD)
            c1 = await _login(client, "compliance1", COMPLIANCE_PASSWORD)
            approval_id = await _create_pending_risk_approval(client, llm, advisor)

            resp = await client.post(
                f"/api/approvals/{approval_id}/decide",
                json={"decision": "approved", "decision_note": "首次尝试注入超时"},
                headers=c1,
            )
            assert resp.status_code == 200
            await worker.wait_for(approval_id, timeout=10.0)

            # After failure: decision stays approved, execution_status is failed with error message.
            failed = (await client.get(f"/api/approvals/{approval_id}", headers=c1)).json()
            assert failed["status"] == "approved"
            assert failed["execution_status"] == "failed"
            assert "TimeoutError" in (failed["execution_error"] or "")
            assert failed["retry_count"] == 0

            # Trigger compensation retry endpoint -> succeeds cleanly and creates exactly 1 ticket!
            retried = await client.post(f"/api/approvals/{approval_id}/retry", headers=c1)
            assert retried.status_code == 200
            assert retried.json()["approval"]["retry_count"] == 1
            await worker.wait_for(approval_id, timeout=10.0)

            recovered = (await client.get(f"/api/approvals/{approval_id}", headers=c1)).json()
            assert recovered["status"] == "approved"
            assert recovered["execution_status"] == "completed"
            assert recovered["execution_error"] is None
            assert recovered["retry_count"] == 1
            assert recovered["result_message_id"] is not None

            # Retrying an already completed approval is rejected with 409.
            bad_retry = await client.post(f"/api/approvals/{approval_id}/retry", headers=c1)
            assert bad_retry.status_code == 409

            tickets = (await client.get("/api/risk-tickets", headers=c1)).json()
            assert len(tickets) == 1

            # SSE snapshot endpoint immediately returns terminal status for completed approvals.
            sse = await client.get(f"/api/approvals/{approval_id}/events", headers=advisor)
            assert sse.status_code == 200
            assert "completed" in sse.text
    finally:
        await worker.shutdown()
        app.state.agent_graph, app.state.session_factory, app.state.coordination, app.state.approval_worker = prev
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_lock_compare_and_delete_prevents_releasing_other_callers_lock() -> None:
    store = CoordinationStore(redis_url="")
    token_a = await store.acquire_lock("lock:test:1", ttl_seconds=10)
    assert token_a is not None
    # Another caller cannot acquire while held, nor delete using a wrong token.
    assert await store.acquire_lock("lock:test:1", ttl_seconds=10) is None
    assert await store.release_lock("lock:test:1", "wrong-token") is False
    # Correct owner releases cleanly.
    assert await store.release_lock("lock:test:1", token_a) is True
    token_b = await store.acquire_lock("lock:test:1", ttl_seconds=10)
    assert token_b is not None
    assert await store.release_lock("lock:test:1", token_b) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("task_keys", [(None, None), ("first", "second")])
async def test_create_risk_alert_ticket_deduplicates_by_approved_task(task_keys) -> None:
    engine, factory, _llm, graph, _coord, _worker = await _build_env()
    try:
        async with factory() as session:
            args = {
                "client_id": "syn-user-0001",
                "alert_type": "margin_warning",
                "severity": "high",
                "title": "维保预警",
                "detail": "测试去重",
            }
            async def execute(key):
                return await graph.tools.execute(
                    "create_risk_alert_ticket", args, session=session, actor_user_id=1,
                    approval_request_id=999, task_key=key,
                )

            first, second, replay = [await execute(key) for key in (*task_keys, task_keys[0])]
            assert first["ticket_no"] == replay["ticket_no"]
            assert first["deduplicated"] is False
            assert replay["deduplicated"] is True
            assert (first["ticket_no"] == second["ticket_no"]) is (task_keys[0] == task_keys[1])
            rows = list(await session.scalars(select(RiskAlertTicket).where(RiskAlertTicket.approval_request_id == 999)))
            assert len(rows) == len(set(task_keys))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_approval_fails_closed_when_configured_redis_errors(monkeypatch) -> None:
    engine, factory, llm, graph, _coord, worker = await _build_env()
    store = CoordinationStore(redis_url="redis://localhost")
    store._redis = AsyncMock()
    store._redis.get.side_effect = RedisConnectionError("offline")
    store._redis.set.side_effect = RedisConnectionError("offline")
    with pytest.raises(CoordinationUnavailableError, match="Redis lock service"):
        await store.acquire_lock("lock:approval:decide:1")

    monkeypatch.setitem(app.state._state, "agent_graph", graph)
    monkeypatch.setitem(app.state._state, "coordination", store)
    monkeypatch.setitem(app.state._state, "approval_worker", worker)
    monkeypatch.setitem(app.state._state, "session_factory", factory)

    async def override_session():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, override_session)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            advisor = await _login(client, "advisor1", ADVISOR_PASSWORD)
            compliance = await _login(client, "compliance1", COMPLIANCE_PASSWORD)
            approval_id = await _create_pending_risk_approval(client, llm, advisor)
            response = await client.post(
                f"/api/approvals/{approval_id}/decide", headers=compliance, json={"decision": "approved"},
            )
            assert response.status_code == 503
            assert "Redis lock service" in response.json()["detail"]
            state = await client.get(f"/api/approvals/{approval_id}", headers=compliance)
            assert state.json()["status"] == "pending"
    finally:
        await worker.shutdown()
        await engine.dispose()


@pytest.mark.asyncio
async def test_one_approval_can_execute_two_risk_ticket_tasks(monkeypatch):
    engine, factory, llm, graph, coord, worker = await _build_env()
    monkeypatch.setitem(app.state._state, "agent_graph", graph)
    monkeypatch.setitem(app.state._state, "coordination", coord)
    monkeypatch.setitem(app.state._state, "approval_worker", worker)
    monkeypatch.setitem(app.state._state, "session_factory", factory)

    async def override_session():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, override_session)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            advisor = await _login(client, "advisor1", ADVISOR_PASSWORD)
            compliance = await _login(client, "compliance1", COMPLIANCE_PASSWORD)
            approval_id = await _create_pending_risk_approval(client, llm, advisor, multi_task=True)
            result = await client.post(
                f"/api/approvals/{approval_id}/decide?wait=true", headers=compliance, json={"decision": "approved"},
            )
            assert result.status_code == 200
            assert result.json()["execution_status"] == "completed"
        async with factory() as session:
            tickets = list(await session.scalars(
                select(RiskAlertTicket).where(RiskAlertTicket.approval_request_id == approval_id)
            ))
            assert {row.approval_task_key for row in tickets} == {"risk-ticket", "second-risk-ticket"}
    finally:
        await worker.shutdown()
        await engine.dispose()
