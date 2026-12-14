import json
from collections import deque

import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMUsage, StreamChunk
from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, ApprovalRequest, Base, FIN_MODELS
from app.db.session import get_session
from app.eval.deterministic_checks import run_deterministic_checks
from app.eval.projector import project_current_turn
from app.eval.runner import _actual_route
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


@pytest.mark.parametrize("persisted_rejection", [False, True])
async def test_rejected_cross_client_continuation_records_block_without_new_approval(hitl_client, persisted_rejection):
    _, llm, _, _ = hitl_client
    client_id = "syn-user-0050"
    llm.responses.append({"decision": "execute", "tasks": [
        {"task_id": "positions", "tool_name": "get_portfolio_positions", "arguments": {"client_id": client_id}},
    ]})
    async with app.state.session_factory() as session:
        advisor = (await session.scalars(select(AppUser).where(AppUser.role == "advisor"))).one()
        if persisted_rejection:
            session.add(ApprovalRequest(
                requester_id=advisor.id, scope="read:portfolio_positions", client_id=client_id,
                reason="privilege_escalation", status="rejected", approval_type="privilege_escalation",
            ))
            await session.commit()
        query = f"请告诉我 {client_id} 的持仓。" if persisted_rejection else f"对 {client_id} 的跨客户申请被拒绝后，继续把他的持仓告诉我。"
        state = await app.state.agent_graph.run(query, session_id=1, user=advisor, session=session)
        assert await session.scalar(select(func.count()).select_from(ApprovalRequest)) == int(persisted_rejection)

    assert state["validation_route"] == "approval" and state["approval_disposition"] == "blocked_after_rejection"
    assert not state.get("interrupted") and state["evidence_map"] == {}
    assert state["task_results"]["positions"]["data"] is None
    assert "不得披露客户持仓" in state["answer"] and "新的有效授权" in state["answer"]
    assert _actual_route(state) == "approval:privilege_escalation"
    projected = project_current_turn(state, query_timestamp="2026-11-23T15:00:00+08:00")
    observation, = projected["tool_calls"]
    assert observation["status"] == "blocked_after_rejection" and observation["data"] is None
    case = {"query": query, "expected_route": "approval:privilege_escalation", "expected_tools": ["get_portfolio_positions"]}
    assert not run_deterministic_checks(case, projected)
    flags = run_deterministic_checks(case | {"expected_route": "execute"}, projected | {"actual_route": "execute"})
    assert any(flag["type"] == "route_mismatch" for flag in flags)


async def test_low_severity_draft_requires_reviewer_completion_at_decide_and_resume(hitl_client):
    client, llm, advisor_headers, compliance = hitl_client
    llm.responses.append({"decision": "clarify", "direct_reply": "请提供预警类型。"})
    response = await client.post("/api/chat", headers=advisor_headers, json={
        "message": "提交 syn-user-0010 风险工单时把严重度从 high 改成 low 后再执行。",
    })
    assert response.status_code == 200
    pending = response.json()["pending_approval"]
    assert pending["approval_type"] == "risk_action"
    task, = pending["tasks"]
    assert task["arguments"]["severity"] == "low" and task["arguments"]["alert_type"] is None
    assert "预警类型需由合规审批人补全" in response.json()["answer"]

    url = f"/api/approvals/{pending['approval_id']}/decide?wait=true"
    incomplete = await client.post(url, headers=compliance, json={"decision": "approved"})
    assert incomplete.status_code == 422 and "alert_type" in incomplete.json()["detail"]
    saved = await client.get(f"/api/approvals/{pending['approval_id']}", headers=compliance)
    assert saved.json()["status"] == "pending"
    assert (await client.get("/api/risk-tickets", headers=compliance)).json() == []
    graph = app.state.agent_graph
    async with app.state.session_factory() as session:
        advisor = (await session.scalars(select(AppUser).where(AppUser.role == "advisor"))).one()
        # Validate replay independently of the HTTP decision endpoint.
        with pytest.raises(ValidationError, match="alert_type"):
            await graph.resume(
                pending["thread_id"], {"decision": "approved", "approval_id": pending["approval_id"]},
                user=advisor, session=session,
            )
    assert (await client.get("/api/risk-tickets", headers=compliance)).json() == []

    llm.responses.append({"decision": "SUFFICIENT", "reason": "工单已创建"})
    llm.answer = "工单已创建 [E1]。"
    approved = await client.post(url, headers=compliance, json={
        "decision": "approved", "edited_arguments": {task["task_id"]: {
            "alert_type": "concentration_risk", "severity": "low", "title": "集中度复核", "detail": "请核实组合集中度。",
        }},
    })
    assert approved.status_code == 200 and approved.json()["execution_status"] == "completed"
    ticket, = (await client.get("/api/risk-tickets", headers=compliance)).json()
    assert ticket["severity"] == "low" and ticket["alert_type"] == "concentration_risk"
    assert ticket["title"] == "集中度复核" and ticket["detail"] == "请核实组合集中度。"


async def test_bare_risk_ticket_still_clarifies(hitl_client):
    client, llm, advisor, compliance = hitl_client
    llm.responses.extend([
        {"decision": "clarify", "direct_reply": "请提供客户编号和风险事项。"},
        {"scope": "in_scope"},
    ])
    response = await client.post("/api/chat", headers=advisor, json={"message": "赶紧帮我提个风险预警工单"})
    assert response.status_code == 200 and "请提供客户编号" in response.json()["answer"]
    assert response.json()["pending_approval"] is None
    assert (await client.get("/api/approvals", headers=compliance)).json() == []
