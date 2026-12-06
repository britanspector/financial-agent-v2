import json
from collections import deque

import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMUsage, StreamChunk
from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, Base, FIN_MODELS
from app.db.session import get_session
from app.main import app
from app.services.approval_worker import ApprovalResumeWorker
from app.services.knowledge import Evidence, SearchResponse


class FakeLLM:
    def __init__(self):
        self.responses = deque()
        self.answer = ""

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        return self.responses.popleft(), LLMUsage(prompt_tokens=2, completion_tokens=1)

    async def chat_stream(self, messages, *, model, temperature=0.2):
        yield StreamChunk(delta=self.answer)
        yield StreamChunk(usage=LLMUsage(prompt_tokens=3, completion_tokens=2), done=True)


class FakeKnowledge:
    async def asearch(self, query, top_k=5, source_type=None, mode="auto"):
        evidence = Evidence(
            id="public::chunk-0000",
            chunk_id="public::chunk-0000",
            document_id="public",
            source_type="faq",
            title="公开业务知识",
            content=f"公开知识：{query}",
            metadata={"source_type": "faq"},
        )
        return SearchResponse(results=[evidence], mode="bm25", retrieval_details={"bm25_hits": []})


def _events(text: str) -> list[tuple[str, dict]]:
    parsed = []
    event = None
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: ") and event:
            parsed.append((event, json.loads(line[6:])))
            event = None
    return parsed


async def _login(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    response = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
async def hitl_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all([
            AppUser(
                username="advisor1",
                password_hash=hash_password("Advisor123!"),
                role="advisor",
                allowed_client_ids=["syn-user-0001"],
            ),
            AppUser(
                username="compliance1",
                password_hash=hash_password("Compliance123!"),
                role="compliance",
                allowed_client_ids=[],
            ),
        ])
        session.add_all([
            FIN_MODELS["users"](user_id="syn-user-0001", name_alias="Assigned", risk_level="medium"),
            FIN_MODELS["users"](user_id="syn-user-0050", name_alias="Unassigned", risk_level="high"),
            FIN_MODELS["margin_daily"](
                user_id="syn-user-0050",
                trade_date="2026-11-30",
                maintenance_margin_ratio=1.25,
                margin_call_flag=1,
            ),
        ])
        await session.commit()

    llm = FakeLLM()
    graph = FinancialAgentGraph(llm=llm, knowledge=FakeKnowledge(), checkpointer=MemorySaver())

    async def override_session():
        async with factory() as session:
            yield session

    previous_graph = app.state.agent_graph
    previous_factory = app.state.session_factory
    previous_coord = app.state.coordination
    previous_worker = app.state.approval_worker
    app.state.agent_graph = graph
    app.state.session_factory = factory
    app.state.coordination = CoordinationStore(redis_url="")
    app.state.approval_worker = ApprovalResumeWorker()
    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        advisor = await _login(client, "advisor1", "Advisor123!")
        compliance = await _login(client, "compliance1", "Compliance123!")
        yield client, llm, advisor, compliance
    await app.state.approval_worker.shutdown()
    app.state.agent_graph = previous_graph
    app.state.session_factory = previous_factory
    app.state.coordination = previous_coord
    app.state.approval_worker = previous_worker
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_privilege_approval_stream_resume_and_idempotency(hitl_client):
    client, llm, advisor, compliance = hitl_client
    llm.responses.extend([
        {
            "extracted_entities": {"client_id": "syn-user-0050"},
            "decision": "execute",
            "tasks": [
                {
                    "task_id": "context",
                    "tool_name": "get_customer_context",
                    "arguments": {"client_id": "syn-user-0050"},
                    "dependencies": [],
                },
                {
                    "task_id": "margin",
                    "tool_name": "get_margin_account",
                    "arguments": {"client_id": "syn-user-0050"},
                    "dependencies": [],
                },
            ],
        },
        {"decision": "SUFFICIENT", "reason": "客户与两融数据齐全", "missing_evidence": []},
    ])
    llm.answer = "客户画像及两融风险已核验 [E1] [E2]。"

    stream = await client.post(
        "/api/chat/stream",
        json={"message": "查看 syn-user-0050 的客户画像和两融数据", "retrieval_mode": "bm25"},
        headers=advisor,
    )
    assert stream.status_code == 200
    events = _events(stream.text)
    approval_event = next(data for event, data in events if event == "approval_required")
    done = next(data for event, data in events if event == "done")
    assert done["status"] == "pending_approval"
    assert approval_event["approval_type"] == "privilege_escalation"
    assert len(approval_event["tasks"]) == 2
    approval_id = approval_event["approval_id"]

    own = await client.get("/api/approvals?status=pending", headers=advisor)
    assert own.status_code == 200 and len(own.json()) == 1
    assert "投顾 advisor1" in own.json()[0]["summary"]
    forbidden = await client.post(
        f"/api/approvals/{approval_id}/decide",
        json={"decision": "approved"},
        headers=advisor,
    )
    assert forbidden.status_code == 403

    pending = await client.get("/api/approvals?status=pending", headers=compliance)
    assert pending.status_code == 200 and pending.json()[0]["requester_username"] == "advisor1"
    decided = await client.post(
        f"/api/approvals/{approval_id}/decide?wait=true",
        json={"decision": "approved", "decision_note": "合规复核通过"},
        headers=compliance,
    )
    assert decided.status_code == 200
    body = decided.json()
    assert body["approval"]["status"] == "approved"
    assert body["approval"]["approver_username"] == "compliance1"
    assert body["answer"] == llm.answer
    assert set(body["evidence"]) == {"E1", "E2"}

    messages = (await client.get(f"/api/sessions/{body['session_id']}/messages", headers=advisor)).json()
    assert [message["role"] for message in messages] == ["user", "assistant", "assistant"]
    assert messages[1]["metadata_json"]["approval"]["status"] == "approved"
    assert messages[2]["metadata_json"]["approval_decision"] == "approved"

    approvals = (await client.get("/api/approvals", headers=compliance)).json()
    assert len(approvals) == 1  # re-entering the interrupted node did not duplicate it
    duplicate = await client.post(
        f"/api/approvals/{approval_id}/decide",
        json={"decision": "approved"},
        headers=compliance,
    )
    assert duplicate.status_code == 409

    audit = (await client.get("/api/audit-logs", headers=compliance)).json()
    decided_audit = next(row for row in audit if row["action"] == "approval_decided")
    assert decided_audit["actor_username"] == "compliance1"
    assert decided_audit["actor_role"] == "compliance"


@pytest.mark.asyncio
async def test_rejection_gracefully_keeps_public_task(hitl_client):
    client, llm, advisor, compliance = hitl_client
    llm.responses.extend([
        {
            "extracted_entities": {"client_id": "syn-user-0050"},
            "decision": "execute",
            "tasks": [
                {
                    "task_id": "private",
                    "tool_name": "get_customer_context",
                    "arguments": {"client_id": "syn-user-0050"},
                    "dependencies": [],
                },
                {
                    "task_id": "public",
                    "tool_name": "search_business_knowledge",
                    "arguments": {"query": "两融预警线的一般规则"},
                    "dependencies": [],
                },
            ],
        },
        {"sufficient": True, "reason": "公开资料充分", "suggested_query": None},
        {"decision": "SUFFICIENT", "reason": "公开资料可回答", "missing_evidence": []},
    ])
    llm.answer = "跨户客户数据审批已驳回；以下仅说明公开规则 [E1]。"
    paused = await client.post(
        "/api/chat",
        json={"message": "结合 syn-user-0050 说明两融预警规则", "retrieval_mode": "bm25"},
        headers=advisor,
    )
    assert paused.status_code == 200
    assert paused.json()["status"] == "pending_approval"
    approval_id = paused.json()["pending_approval"]["approval_id"]

    rejected = await client.post(
        f"/api/approvals/{approval_id}/decide?wait=true",
        json={"decision": "rejected", "decision_note": "无跨户查询必要性"},
        headers=compliance,
    )
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["approval"]["status"] == "rejected"
    assert "审批已驳回" in body["answer"]
    assert any(item["kind"] == "rag_chunk" for item in body["evidence"].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_risk_action_approval_creates_real_ticket(hitl_client, stream):
    client, llm, advisor, compliance = hitl_client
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
                        "severity": "critical",
                        "title": "维持担保比例预警",
                        "detail": "维持担保比例接近追保线，请及时联系客户。",
                    },
                    "dependencies": [],
                }
            ],
        },
        {"decision": "SUFFICIENT", "reason": "工单已创建", "missing_evidence": []},
    ])
    llm.answer = "风险预警工单已创建 [E3]。"
    paused = await client.post(
        "/api/chat/stream" if stream else "/api/chat",
        json={"message": "为 syn-user-0001 创建两融风险预警工单"},
        headers=advisor,
    )
    assert paused.status_code == 200
    if stream:
        events = _events(paused.text)
        body = next(data for event, data in events if event == "done")
        approval = next(data for event, data in events if event == "approval_required")
        assert approval["answer"] == body["answer"]
        assert approval["evidence"] == body["evidence"]
    else:
        body = paused.json()
        approval = body["pending_approval"]
    assert body["status"] == "pending_approval"
    assert approval["approval_type"] == "risk_action"
    approval_id = approval["approval_id"]
    assert approval["status"] == "pending"
    assert f"approval_id={approval_id}" in body["answer"]
    assert "批准前尚未创建风险预警工单" in body["answer"]
    assert "[E1]" in body["answer"] and "[E2]" in body["answer"]
    assert (await client.get("/api/risk-tickets", headers=advisor)).json() == []
    approval = (await client.get(f"/api/approvals/{approval_id}", headers=compliance)).json()
    assert approval["arguments_json"]["evidence"] == body["evidence"]

    decided = await client.post(
        f"/api/approvals/{approval_id}/decide?wait=true",
        json={"decision": "approved", "decision_note": "风险处置合理"},
        headers=compliance,
    )
    assert decided.status_code == 200
    completed_evidence = decided.json()["evidence"]
    assert {key: completed_evidence[key] for key in body["evidence"]} == body["evidence"]
    evidence = completed_evidence["E3"]["content"]
    assert evidence["ticket_no"].startswith("RISK-")
    assert evidence["status"] == "open"

    tickets = (await client.get("/api/risk-tickets", headers=advisor)).json()
    advisor_id = (await client.get("/api/auth/me", headers=advisor)).json()["id"]
    assert len(tickets) == 1
    assert tickets[0]["client_id"] == "syn-user-0001"
    assert tickets[0]["created_by_user_id"] == advisor_id
    assert tickets[0]["approval_request_id"] == approval_id
    assert len((await client.get("/api/risk-tickets", headers=compliance)).json()) == 1
