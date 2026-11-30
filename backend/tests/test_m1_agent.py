import asyncio
from collections import deque

import pytest
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMUsage, StreamChunk
from app.agent.rag_subgraph import RAGSubgraph
from app.db.models import AppUser, Base, ChatSession
from app.services.knowledge import Evidence, SearchResponse


class FakeLLM:
    def __init__(self, json_responses, answer="Grounded answer [E1]."):
        self.responses = deque(json_responses)
        self.answer = answer
        self.json_calls = []

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        self.json_calls.append({"messages": messages, "model": model})
        return self.responses.popleft(), LLMUsage(prompt_tokens=2, completion_tokens=1)

    async def chat_stream(self, messages, *, model, temperature=0.2):
        midpoint = max(1, len(self.answer) // 2)
        yield StreamChunk(delta=self.answer[:midpoint])
        yield StreamChunk(delta=self.answer[midpoint:])
        yield StreamChunk(usage=LLMUsage(prompt_tokens=3, completion_tokens=2), done=True)


class FakeKnowledge:
    def __init__(self):
        self.queries = []

    async def asearch(self, query, top_k=5, source_type=None, mode="auto"):
        self.queries.append(query)
        chunk = Evidence(
            id="doc::chunk-0000",
            chunk_id="doc::chunk-0000",
            document_id="doc",
            source_type="faq",
            title="FAQ",
            content=f"evidence for {query}",
            metadata={"source_type": "faq"},
        )
        return SearchResponse(results=[chunk], mode="bm25", retrieval_details={"bm25_hits": []})


@pytest.fixture
async def db_context():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        user = AppUser(username="advisor1", password_hash="unused", role="advisor", allowed_client_ids=["syn-user-0001"])
        session.add(user)
        await session.flush()
        chat = ChatSession(user_id=user.id, title="test")
        session.add(chat)
        await session.commit()
        await session.refresh(user)
        await session.refresh(chat)
        yield session, user, chat
    await engine.dispose()


@pytest.mark.asyncio
async def test_rag_rewrites_then_stops_when_sufficient():
    llm = FakeLLM([
        {"sufficient": False, "reason": "too broad", "suggested_query": "specific query"},
        {"sufficient": True, "reason": "covered", "suggested_query": None},
    ])
    knowledge = FakeKnowledge()
    result = await RAGSubgraph(knowledge, llm).run("original", source_type="business_knowledge", mode="bm25")
    assert result.attempts == 2
    assert result.sufficient is True
    assert result.queries_tried == ["original", "specific query"]
    assert knowledge.queries == ["original", "specific query"]


@pytest.mark.asyncio
async def test_rag_stops_after_two_failed_grades():
    llm = FakeLLM([
        {"sufficient": False, "reason": "missing", "suggested_query": "rewrite one"},
        {"sufficient": False, "reason": "still missing", "suggested_query": "unused"},
    ])
    result = await RAGSubgraph(FakeKnowledge(), llm).run("original", mode="bm25")
    assert result.attempts == 2
    assert result.sufficient is False


@pytest.mark.asyncio
async def test_main_graph_parallel_tools_citations_and_guard(db_context):
    session, user, chat = db_context
    llm = FakeLLM([
        {
            "extracted_entities": {"client_id": "syn-user-0001"},
            "decision": "execute",
            "tasks": [
                {"task_id": "context", "tool_name": "get_customer_context", "arguments": {"client_id": "syn-user-0001"}, "dependencies": []},
                {"task_id": "positions", "tool_name": "get_portfolio_positions", "arguments": {"client_id": "syn-user-0001"}, "dependencies": []},
            ],
        },
        {"decision": "SUFFICIENT", "reason": "enough", "missing_evidence": []},
    ])
    graph = FinancialAgentGraph(llm=llm, knowledge=FakeKnowledge(), checkpointer=MemorySaver())
    active = 0
    max_active = 0

    async def execute(name, arguments, *, session, retrieval_mode):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"tool": name, "client_id": arguments["client_id"]}

    graph.tools.execute = execute
    state = await graph.run("summarize", session_id=chat.id, user=user, session=session, retrieval_mode="bm25", thread_id="parallel")
    assert max_active == 2
    assert state["answer"] == "Grounded answer [E1]."
    assert list(state["evidence_map"]) == ["E1", "E2"]
    assert state["guard_flags"] == []


@pytest.mark.asyncio
async def test_validator_schema_error_repairs_plan(db_context):
    session, user, chat = db_context
    llm = FakeLLM([
        {
            "extracted_entities": {}, "decision": "execute",
            "tasks": [{"task_id": "bad", "tool_name": "get_customer_context", "arguments": {}, "dependencies": []}],
        },
        {
            "extracted_entities": {}, "decision": "execute",
            "tasks": [{"task_id": "fixed", "tool_name": "get_customer_context", "arguments": {"client_id": "syn-user-0001"}, "dependencies": []}],
        },
        {"decision": "SUFFICIENT", "reason": "enough", "missing_evidence": []},
    ])
    graph = FinancialAgentGraph(llm=llm, knowledge=FakeKnowledge(), checkpointer=MemorySaver())

    async def execute(name, arguments, *, session, retrieval_mode):
        return {"client_id": arguments["client_id"]}

    graph.tools.execute = execute
    state = await graph.run("context", session_id=chat.id, user=user, session=session, retrieval_mode="bm25", thread_id="repair")
    assert state["repair_count"] == 1
    assert state["task_results"]["fixed"]["status"] == "success"
    assert sum(item["node"] == "planner" for item in state["trace"]) == 2


@pytest.mark.asyncio
async def test_rbac_rejection_degrades_to_public_knowledge(db_context):
    session, user, chat = db_context
    llm = FakeLLM([
        {
            "extracted_entities": {}, "decision": "execute",
            "tasks": [
                {"task_id": "private", "tool_name": "get_customer_context", "arguments": {"client_id": "syn-user-0050"}, "dependencies": []},
                {"task_id": "public", "tool_name": "search_business_knowledge", "arguments": {"query": "account"}, "dependencies": []},
            ],
        },
        {"sufficient": True, "reason": "found", "suggested_query": None},
        {"decision": "SUFFICIENT", "reason": "public evidence available", "missing_evidence": []},
    ])
    graph = FinancialAgentGraph(llm=llm, knowledge=FakeKnowledge(), checkpointer=MemorySaver())
    state = await graph.run("compare", session_id=chat.id, user=user, session=session, retrieval_mode="bm25", thread_id="rbac")
    assert state["interrupted"] is True
    approval_id = state["interrupt_payload"]["approval_id"]
    state = await graph.resume(
        "rbac",
        {"approval_id": approval_id, "decision": "rejected", "decision_note": "out of scope"},
        user=user,
        session=session,
    )
    assert state["task_results"]["private"]["status"] == "rejected_by_approver"
    assert state["task_results"]["public"]["status"] == "success"
    assert any(item["kind"] == "rag_chunk" for item in state["evidence_map"].values())


@pytest.mark.asyncio
async def test_evidence_gate_replans_and_reuses_success(db_context):
    session, user, chat = db_context
    plan = {
        "extracted_entities": {}, "decision": "execute",
        "tasks": [{"task_id": "context", "tool_name": "get_customer_context", "arguments": {"client_id": "syn-user-0001"}, "dependencies": []}],
    }
    llm = FakeLLM([
        plan,
        {"decision": "NEED_REPLAN", "reason": "double check", "missing_evidence": ["confirmation"]},
        plan,
        {"decision": "SUFFICIENT", "reason": "confirmed", "missing_evidence": []},
    ])
    graph = FinancialAgentGraph(llm=llm, knowledge=FakeKnowledge(), checkpointer=MemorySaver())
    executions = 0

    async def execute(name, arguments, *, session, retrieval_mode):
        nonlocal executions
        executions += 1
        return {"client_id": arguments["client_id"]}

    graph.tools.execute = execute
    state = await graph.run("context", session_id=chat.id, user=user, session=session, retrieval_mode="bm25", thread_id="replan")
    assert executions == 1
    assert state["replan_count"] == 1
    assert state["task_results"]["context"]["reused"] is True
