"""M4-A context, long-term memory, telemetry, and trace coverage."""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.context_manager import ContextManager
from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMUsage, StreamChunk
from app.agent.memory_store import extract_and_store_memories
from app.core.security import hash_password
from app.db.models import AppUser, Base, UserMemory
from app.db.session import get_session
from app.main import app


class SummaryLLM:
    def __init__(self):
        self.calls = 0

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        self.calls += 1
        return {"facts": ["用户长期关注贵州茅台", "风险约束为最大回撤 10%"]}, LLMUsage(
            prompt_tokens=40, completion_tokens=12, cached_tokens=8, latency_ms=7
        )


@pytest.mark.asyncio
async def test_context_manager_budget_cache_retrieval_and_metrics():
    llm = SummaryLLM()
    history = [
        {"role": "user", "content": "我长期关注贵州茅台及其消费行业风险，请记住最大回撤限制。"},
        {"role": "assistant", "content": "已记录贵州茅台和风险约束。"},
    ]
    history.extend(
        {"role": "assistant" if index % 2 else "user", "content": f"普通历史消息 {index} " + "background " * 18}
        for index in range(8)
    )
    history.append({"role": "user", "content": "贵州茅台现在有哪些风险？"})

    under = await ContextManager(llm=llm, budget_tokens=2000, recent_n=2).select_context(
        session_id=11,
        history=history[:2],
        current_query="简短问题",
        long_term_memories=[],
        system_and_tools="fixed tools",
    )
    assert under.metrics.original_history_tokens <= under.metrics.budget_tokens
    assert under.metrics.summary_facts_count == 0
    assert under.recent_turns == history[:2]

    manager = ContextManager(llm=llm, budget_tokens=150, recent_n=2, retrieval_top_k=3)
    first = await manager.select_context(
        session_id=12,
        history=history,
        current_query="贵州茅台现在有哪些风险？",
        long_term_memories=[{"id": 9, "category": "preference", "content": "偏好低波动分析"}],
        system_and_tools="fixed tools",
    )
    second = await manager.select_context(
        session_id=12,
        history=history,
        current_query="贵州茅台现在有哪些风险？",
        long_term_memories=[{"id": 9, "category": "preference", "content": "偏好低波动分析"}],
        system_and_tools="fixed tools",
    )
    assert first.metrics.original_history_tokens > first.metrics.budget_tokens
    assert first.metrics.compression_ratio < 1
    assert first.metrics.retrieved_history_hits >= 1
    assert first.metrics.layer_tokens["system_and_tools"] > 0
    assert first.metrics.layer_tokens["long_term_memory"] > 0
    assert first.metrics.selected_history_tokens == sum(
        first.metrics.layer_tokens[name]
        for name in ("stable_summary", "retrieved_history", "recent_turns")
    )
    assert first.summary_llm_call and first.summary_llm_call["stage"] == "context_summary"
    assert second.metrics.summary_cache_hit is True
    assert second.summary_llm_call is None
    assert llm.calls == 1
    assert second.recent_turns[-1]["content"] == "贵州茅台现在有哪些风险？"


class ExtractionLLM:
    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        return {
            "memories": [
                {"category": "preference", "content": "偏好低波动、长期投资"},
                {"category": "preference", "content": "偏好低波动、长期投资"},
            ]
        }, LLMUsage(prompt_tokens=8, completion_tokens=4)


@pytest.mark.asyncio
async def test_background_memory_extraction_deduplicates():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        user = AppUser(username="memory-user", password_hash="x", role="advisor", allowed_client_ids=[])
        session.add(user)
        await session.commit()
        await session.refresh(user)
        user_id = user.id
    kwargs = {
        "user_id": user_id,
        "session_id": 42,
        "user_message": "我偏好低波动、长期投资，请记住。",
        "assistant_answer": "好的。",
    }
    await extract_and_store_memories(ExtractionLLM(), factory, **kwargs)
    await extract_and_store_memories(ExtractionLLM(), factory, **kwargs)
    async with factory() as session:
        count = await session.scalar(select(func.count()).select_from(UserMemory))
        row = (await session.execute(select(UserMemory))).scalar_one()
    assert count == 1
    assert row.source_session_id == 42
    await engine.dispose()


class ChatLLM:
    def __init__(self):
        self.json_calls: list[list[dict]] = []
        self.writer_calls: list[list[dict]] = []

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        self.json_calls.append(list(messages))
        if str(messages[0]["content"]).startswith("Verify evidence"):
            return {"decision": "SUFFICIENT", "reason": "enough", "missing_evidence": []}, LLMUsage(
                prompt_tokens=12, completion_tokens=3, cached_tokens=2, latency_ms=2
            )
        if "再开一个新会话" in str(messages[-1]["content"]):
            return {
                "extracted_entities": {},
                "decision": "execute",
                "direct_reply": None,
                "tasks": [{
                    "task_id": "knowledge",
                    "tool_name": "search_business_knowledge",
                    "arguments": {"query": "低波动"},
                    "dependencies": [],
                }],
            }, LLMUsage(prompt_tokens=20, completion_tokens=6, cached_tokens=5, latency_ms=4)
        return {
            "extracted_entities": {},
            "decision": "no_tool",
            "direct_reply": "已按你的长期偏好处理。",
            "tasks": [],
        }, LLMUsage(prompt_tokens=20, completion_tokens=6, cached_tokens=5, latency_ms=4)

    async def chat_stream(self, messages, *, model, temperature=0.2):
        self.writer_calls.append(list(messages))
        yield StreamChunk(delta="grounded [E1]")
        yield StreamChunk(usage=LLMUsage(prompt_tokens=10, completion_tokens=2), done=True)


def _sse_events(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    current = ""
    for line in text.replace("\r\n", "\n").splitlines():
        if line.startswith("event: "):
            current = line[7:]
        elif line.startswith("data: ") and current:
            events.append((current, json.loads(line[6:])))
            current = ""
    return events


@pytest.fixture
async def m4_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all([
            AppUser(username="advisor1", password_hash=hash_password("Advisor123!"), role="advisor", allowed_client_ids=[]),
            AppUser(username="compliance1", password_hash=hash_password("Compliance123!"), role="compliance", allowed_client_ids=[]),
        ])
        await session.commit()

    async def override_session():
        async with factory() as session:
            yield session

    llm = ChatLLM()
    previous_graph = app.state.agent_graph
    graph = FinancialAgentGraph(llm=llm, checkpointer=MemorySaver())

    async def execute(name, arguments, **kwargs):
        return {"query": arguments["query"], "result": "low volatility evidence"}

    graph.tools.execute = execute
    app.state.agent_graph = graph
    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        advisor_login = await client.post("/api/auth/login", json={"username": "advisor1", "password": "Advisor123!"})
        compliance_login = await client.post("/api/auth/login", json={"username": "compliance1", "password": "Compliance123!"})
        yield (
            client,
            {"Authorization": f"Bearer {advisor_login.json()['access_token']}"},
            {"Authorization": f"Bearer {compliance_login.json()['access_token']}"},
            llm,
        )
    app.state.agent_graph = previous_graph
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_memory_crud_isolation_chat_telemetry_persistence_and_injection(m4_client):
    client, advisor, compliance, llm = m4_client
    created = await client.post(
        "/api/memories",
        json={"category": "preference", "content": "所有分析优先考虑低波动"},
        headers=advisor,
    )
    assert created.status_code == 200
    memory_id = created.json()["id"]
    assert (await client.get("/api/memories", headers=compliance)).json() == []
    assert (await client.patch(
        f"/api/memories/{memory_id}", json={"content": "越权修改"}, headers=compliance
    )).status_code == 404

    updated = await client.patch(
        f"/api/memories/{memory_id}",
        json={"category": "domain_constraint", "content": "所有分析优先考虑低波动"},
        headers=advisor,
    )
    assert updated.status_code == 200 and updated.json()["category"] == "domain_constraint"
    assert len((await client.get("/api/memories?category=domain_constraint", headers=advisor)).json()) == 1

    response = await client.post("/api/chat", json={"message": "给我一份新分析"}, headers=advisor)
    assert response.status_code == 200
    body = response.json()
    assert body["llm_calls"] and body["llm_calls"][0]["stage"] == "planner"
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "cache_hit_rate", "latency_ms"):
        assert key in body["llm_calls"][0]
    assert body["context_metrics"]["long_term_memory_count"] == 1
    assert body["trace_edges"][0] == {"from": "START", "to": "load_context", "label": None}
    assert body["trace_edges"][-1]["to"] == "END"
    assert any("所有分析优先考虑低波动" in message["content"] for message in llm.json_calls[0])

    messages = (await client.get(f"/api/sessions/{body['session_id']}/messages", headers=advisor)).json()
    metadata = messages[-1]["metadata_json"]
    assert metadata["llm_calls"] == body["llm_calls"]
    assert metadata["context_metrics"] == body["context_metrics"]
    assert metadata["trace_edges"] == body["trace_edges"]

    stream = await client.post("/api/chat/stream", json={"message": "再开一个新会话"}, headers=advisor)
    done = next(data for event, data in _sse_events(stream.text) if event == "done")
    assert [call["stage"] for call in done["llm_calls"]] == ["planner", "evidence_gate", "writer"]
    assert done["context_metrics"]["long_term_memory_count"] == 1
    assert done["trace_edges"][-1]["to"] == "END"
    assert done["trace"][-1]["node"] == "post_guard"
    assert any("所有分析优先考虑低波动" in message["content"] for message in llm.writer_calls[0])

    deleted = await client.delete(f"/api/memories/{memory_id}", headers=advisor)
    assert deleted.json() == {"deleted": True}
    assert (await client.get("/api/memories", headers=advisor)).json() == []


def test_memory_hygiene_rejects_baselines_and_unscoped_risk_notes():
    from app.agent.memory_store import _is_low_signal_or_baseline

    assert _is_low_signal_or_baseline("domain_constraint", "用户明确要求不要提供买卖建议") is True
    assert _is_low_signal_or_baseline("risk_note", "该客户维持担保比例偏低") is True
    assert _is_low_signal_or_baseline("risk_note", "客户 syn-user-0001：低风险评级但开通两融，存在适当性错配") is False
    assert _is_low_signal_or_baseline("preference", "投顾偏好：回复优先用指标表格和要点呈现结论") is False
