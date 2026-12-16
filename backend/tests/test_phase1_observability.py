import asyncio
import json
import secrets
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from langgraph.errors import GraphInterrupt
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import State

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import QwenLLMClient
from app.agent.rag_subgraph import RAGSubgraph
from app.core.config import settings
from app.core.redis_client import CoordinationStore
from app.core.security import create_access_token
from app.db.models import AgentObservation, AgentTrace, AppUser, AuditLog, Base, ChatMessage, EvalCaseResult, EvalRun, FIN_MODELS
from app.db.session import get_session
from app.eval.judge import ALL_LAYERS
from app.eval.runner import load_golden_set, run_evaluation
from app.eval.worker import EvalRunWorker
from app.main import app
from app.services.approval_worker import ApprovalResumeWorker
from app.services.chat_stream_manager import ChatStreamManager
from app.services.knowledge import Evidence, SearchResponse
from app.services.observability import TraceCollector, get_active_collector, sanitize_payload, trace_span
from app.services.policy_service import PolicyService


REVISION = "0010_local_observability_traces"
PREVIOUS = "0009_s4_indexes_and_policy"
USAGE = {"prompt_tokens": 12, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 3}}
APPROVAL_PLAN = {
    "extracted_entities": {"client_id": "syn-user-0050"},
    "decision": "execute",
    "tasks": [{
        "task_id": "margin", "tool_name": "get_margin_account",
        "arguments": {"client_id": "syn-user-0050"}, "dependencies": [],
    }],
}
DIRECT_PLAN = {"decision": "no_tool", "direct_reply": "本地回复 [E99]"}


def test_sqlite_migration_round_trip_and_idempotence(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setattr(settings, "database_sync_url", url)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    migration = ScriptDirectory.from_config(config).get_revision(REVISION).module
    command.upgrade(config, PREVIOUS)
    engine = sa.create_engine(url)
    try:
        # Revision 0001 uses current metadata. Strip the new schema to emulate a real 0009 database.
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            migration.downgrade()
            columns = [column for column in EvalCaseResult.__table__.columns if column.name not in {"id", "trace_id"}]
            values = {}
            for column in columns:
                if column.nullable:
                    continue
                values[column.name] = {
                    int: 0, str: "legacy", bool: False, list: "[]", dict: "{}", datetime: "2026-01-01",
                }.get(column.type.python_type, "{}")
            names = ", ".join(values)
            placeholders = ", ".join(f":{name}" for name in values)
            connection.execute(sa.text(f"INSERT INTO eval_case_results ({names}) VALUES ({placeholders})"), values)

        def assert_upgraded(*, has_prompt_versions=False):
            inspector = sa.inspect(engine)
            for table in (AgentTrace.__table__, AgentObservation.__table__):
                expected = {column.name for column in table.columns}
                if not has_prompt_versions:
                    expected.discard("prompt_versions_json")
                assert expected == {column["name"] for column in inspector.get_columns(table.name)}
                assert {index.name for index in table.indexes} == {index["name"] for index in inspector.get_indexes(table.name)}
            indexes = inspector.get_indexes("eval_case_results")
            assert any(index["column_names"] == ["trace_id"] for index in indexes)
            with engine.connect() as connection:
                assert connection.execute(sa.text("SELECT case_id, trace_id FROM eval_case_results")).one() == ("legacy", None)

        command.upgrade(config, REVISION)
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert_upgraded()
        command.downgrade(config, PREVIOUS)
        inspector = sa.inspect(engine)
        assert not {"agent_traces", "agent_observations"} & set(inspector.get_table_names())
        assert "trace_id" not in {column["name"] for column in inspector.get_columns("eval_case_results")}
        command.upgrade(config, "head")
        assert_upgraded(has_prompt_versions=True)
    finally:
        engine.dispose()


def _json_response(payload):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}], "usage": USAGE})


def _stream_response(text="本地流式回复"):
    chunks = [{"choices": [{"delta": {"content": text}}]}, {"usage": USAGE}]
    return httpx.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n")


class LocalKnowledge:
    async def asearch(self, query, **_kwargs):
        # Both RAG invocations yield control before the grade node runs.
        await asyncio.sleep(0)
        evidence = Evidence(
            id="fixture::chunk-0", chunk_id="fixture::chunk-0", document_id="fixture",
            source_type="faq", title="Fixture", content=query, metadata={},
        )
        return SearchResponse(results=[evidence], mode="bm25", retrieval_details={})


async def test_nested_rag_and_qwen_retries_preserve_concurrent_parentage(monkeypatch):
    monkeypatch.setattr(settings, "llm_fallback_models", "fallback-model")
    retries = Counter()
    secret = f"sk-{secrets.token_hex(12)}"

    async def upstream(request):
        payload = json.loads(request.content)
        if payload["stream"]:
            if payload["model"] == "primary":
                return httpx.Response(503)
            return _stream_response(f"Bearer {secret}")
        prompt = payload["messages"][-1]["content"]
        retries[prompt] += 1
        if payload["model"] == settings.qwen_fast_model:
            if retries[prompt] == 1:
                raise httpx.ReadTimeout("local timeout", request=request)
            return httpx.Response(200, json={"choices": [{"message": {"content": f"invalid {secret}"}}], "usage": USAGE})
        return _json_response({
            "sufficient": "rewritten " in prompt,
            "reason": f"Bearer {secret}",
            "suggested_query": f"rewritten {'business' if 'business' in prompt else 'regulatory'}",
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        llm = QwenLLMClient(api_key=secrets.token_urlsafe(12), client=client)
        rag = RAGSubgraph(LocalKnowledge(), llm)
        trace = TraceCollector("chat", "test", input_preview=f"Bearer {secret}")

        async def search(kind):
            with trace.span(f"tool:search_{kind}_knowledge", stage="tool", input_data={"authorization": secret}):
                assert (await rag.run(kind, mode="bm25")).attempts == 2

        with trace.activate(), trace.span("executor") as root:
            await asyncio.gather(search("regulatory"), search("business"))
            with trace.span("writer"):
                chunks = [chunk async for chunk in llm.chat_stream([{"role": "user", "content": secret}], model="primary")]
            with pytest.raises(GraphInterrupt), trace.span("human_approval") as interrupted:
                raise GraphInterrupt(())
        assert get_active_collector() is None
        assert interrupted.status == "interrupted" and interrupted.level == "WARNING"
        assert chunks[-1].usage.cached_tokens == 3

    by_id = {item.observation_id: item for item in trace.observations}
    tools = [item for item in trace.observations if item.name.startswith("tool:")]
    assert len(tools) == 2 and all(tool.parent_observation_id == root.observation_id for tool in tools)
    for tool in tools:
        spans = [item for item in trace.observations if item.parent_observation_id == tool.observation_id]
        assert [item.name for item in spans] == ["rag:retrieve", "rag:grade_relevance", "rag:rewrite_query", "rag:retrieve", "rag:grade_relevance"]
        for span in [item for item in spans if item.name == "rag:grade_relevance"]:
            generations = [item for item in trace.observations if item.parent_observation_id == span.observation_id]
            assert [(item.attempt_index, item.status, bool(item.is_fallback)) for item in generations] == [
                (1, "error", False), (2, "error", False), (3, "fallback", True),
            ]
            assert generations[1].prompt_tokens == 12
            assert "invalid" in generations[1].output_json["raw"]
            assert generations[-1].output_json["parsed"]["reason"] == "[redacted]"
            assert generations[-1].input_json["response_format"] == {"type": "json_object"}
            assert generations[-1].requested_model == settings.qwen_fast_model
            assert all(secret not in json.dumps(item.input_json) + json.dumps(item.output_json) for item in generations)
    streaming = [item for item in trace.observations if item.name == "chat_stream"]
    assert [item.status for item in streaming] == ["error", "fallback"]
    assert streaming[-1].model == "fallback-model" and streaming[-1].cached_tokens == 3
    assert streaming[-1].input_json["messages"][0]["content"] == "[redacted]"
    assert streaming[-1].output_json == {"raw": "[redacted]"}
    assert by_id[streaming[-1].parent_observation_id].name == "writer"
    assert all(item.duration_ms >= 0 and item.start_offset_ms >= 0 for item in trace.observations)
    assert len(json.dumps(sanitize_payload({"huge": ["x" * 200_000] * 200}))) < 100_000
    assert sanitize_payload(f"Authorization: Bearer {secret}") == "[redacted]"


@pytest.fixture
async def local_env(tmp_path, monkeypatch):
    db = tmp_path / "observability.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    coordination = CoordinationStore(redis_url="")
    policies = PolicyService(coordination)
    async with factory.begin() as session:
        users = {role: AppUser(username=role, password_hash="", role=role, allowed_client_ids=[]) for role in ("admin", "compliance", "advisor")}
        session.add_all(users.values())
        session.add(FIN_MODELS["margin_daily"](user_id="syn-user-0050", trade_date="2026-10-01", maintenance_margin_ratio=1.25))
        await policies.get_all(session)
    headers = {role: {"Authorization": f"Bearer {create_access_token(str(user.id))}"} for role, user in users.items()}
    async def upstream(request):
        payload = json.loads(request.content)
        if payload["stream"]:
            return _stream_response()
        system = payload["messages"][0]["content"]
        user_payload = payload["messages"][-1]["content"]
        if "current_turn_projection" in user_payload:
            return _json_response({"layers": {layer: "1" for layer in ALL_LAYERS}, "judge_reason": "local judge"})
        if "validator_feedback" in user_payload and "syn-user-0050" in user_payload:
            return _json_response(APPROVAL_PLAN)
        if "validator_feedback" in user_payload:
            return _json_response(DIRECT_PLAN)
        if "SUFFICIENT" in system:
            return _json_response({"decision": "SUFFICIENT", "reason": "local evidence", "missing_evidence": []})
        return _json_response({"scope": "in_scope"})

    async def override_session():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, override_session)
    worker = ApprovalResumeWorker()
    manager = ChatStreamManager()
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as model_http,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as api,
    ):
        llm = QwenLLMClient(api_key=secrets.token_urlsafe(12), client=model_http)
        graph = FinancialAgentGraph(llm=llm, knowledge=LocalKnowledge(), policy_service=policies)
        monkeypatch.setattr(app, "state", State({
            "agent_graph": graph, "policy_service": policies, "coordination": coordination,
            "approval_worker": worker, "chat_stream_manager": manager, "session_factory": factory,
        }))
        try:
            yield api, headers, factory, graph, llm, coordination, users
        finally:
            await manager.shutdown()
            await worker.shutdown()
            await coordination.shutdown()
            await engine.dispose()


def _sse(response):
    frames = []
    for frame in response.text.replace("\r\n", "\n").split("\n\n"):
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        if "event" in fields and "data" in fields:
            frames.append((fields["event"], json.loads(fields["data"])))
    return frames


async def _detail(api, headers, trace_id):
    response = await api.get(f"/api/traces/{trace_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def test_chat_chat_stream_and_approval_resume_persist_cross_links(local_env):
    api, headers, factory, *_ = local_env
    advisor, admin = headers["advisor"], headers["admin"]
    response = await api.post("/api/chat", headers=advisor, json={"message": "local chat"})
    assert response.status_code == 200, response.text
    chat = response.json()
    trace = await _detail(api, admin, chat["trace_id"])
    assert (trace["source"], trace["status"], trace["message_id"], trace["session_id"]) == (
        "chat", "completed", chat["message_id"], chat["session_id"],
    )
    assert trace["guard_flag_count"] == 1
    assert any(item["name"] == "post_guard_flags" for item in trace["observations"])
    stream = await api.post("/api/chat/stream", headers=advisor, json={"message": "查看 syn-user-0050 的两融数据"})
    events = dict(_sse(stream))
    done = events["done"]
    pending = await _detail(api, admin, done["trace_id"])
    approval_id = events["approval_required"]["approval_id"]
    assert (pending["source"], pending["status"], pending["approval_request_id"], pending["message_id"]) == (
        "chat_stream", "pending_approval", approval_id, done["message_id"],
    )
    assert any(item["name"] == "hitl_interrupt" for item in pending["observations"])
    assert any(item["name"] == "human_approval" and item["status"] == "interrupted" for item in pending["observations"])

    response = await api.post(
        f"/api/approvals/{approval_id}/decide?wait=true", headers=headers["compliance"], json={"decision": "approved"},
    )
    assert response.status_code == 200, response.text
    async with factory() as session:
        rows = (await session.scalars(sa.select(ChatMessage).where(ChatMessage.role == "assistant").order_by(ChatMessage.id))).all()
        assert len(rows) == 3
        for message in rows:
            assert {"trace_id", "trace", "trace_edges", "llm_calls", "usage", "context_metrics", "evidence"} <= message.metadata_json.keys()
        assert rows[0].metadata_json["trace_id"] == chat["trace_id"]
        assert rows[1].metadata_json["trace_id"] == done["trace_id"]
    resumed = await _detail(api, admin, rows[2].metadata_json["trace_id"])
    assert (resumed["source"], resumed["status"], resumed["approval_request_id"], resumed["session_id"], resumed["message_id"]) == (
        "approval_resume", "completed", approval_id, pending["session_id"], rows[2].id,
    )
    assert any(item["name"] == "financial_agent.resume" for item in resumed["observations"])
    assert any(item["name"] == "tool:get_margin_account" for item in resumed["observations"])


async def test_graph_without_outer_owner_persists_with_caller_transaction(local_env):
    api, headers, factory, graph, _, _, users = local_env
    async with factory.begin() as session:
        result = await graph.run("direct graph", session_id=123, user=users["advisor"], session=session)
    detail = await _detail(api, headers["admin"], result["trace_id"])
    assert detail["session_id"] == 123 and detail["thread_id"] == "session-123"
    assert detail["observations"][0]["name"] == "financial_agent.run"


async def test_stream_stopped_and_failed_traces(local_env):
    api, headers, factory, _, _, coord, users = local_env
    manager = app.state.chat_stream_manager
    started = asyncio.Event()

    class PausableGraph:
        async def run(self, *_, token_callback, **_kwargs):
            with trace_span("writer"):
                await token_callback("partial")
                started.set()
                await asyncio.Event().wait()

    class FailingGraph:
        async def run(self, *_, **_kwargs):
            with trace_span("writer"):
                raise RuntimeError("failed locally")

    run_id = await manager.start_run(
        session_id=123, user=users["advisor"], message="stop", retrieval_mode="bm25", thread_id="stop-thread",
        graph=PausableGraph(), coordination=coord, session_factory=factory,
    )
    await asyncio.wait_for(started.wait(), timeout=3)
    assert (await manager.stop_run(run_id, user_id=users["advisor"].id, coordination=coord))["stopped"]
    events = [event async for event in manager.iter_events(run_id, after_id=0, coordination=coord)]
    done = next(event["data"] for event in events if event["event"] == "done")
    trace = await _detail(api, headers["admin"], done["trace_id"])
    assert trace["status"] == "stopped_by_user" and trace["output_preview"] == "partial"
    assert trace["message_id"] == done["message_id"]
    assert trace["observations"][0]["status"] == "interrupted"
    async with factory() as session:
        message = await session.get(ChatMessage, done["message_id"])
        assert message.metadata_json["trace_id"] == done["trace_id"]

    run_id = await manager.start_run(
        session_id=123, user=users["advisor"], message="fail", retrieval_mode="bm25", thread_id="error-thread",
        graph=FailingGraph(), coordination=coord, session_factory=factory,
    )
    events = [event async for event in manager.iter_events(run_id, after_id=0, coordination=coord)]
    error = next(event["data"] for event in events if event["event"] == "error")
    trace = await _detail(api, headers["admin"], error["trace_id"])
    assert trace["status"] == "error" and "failed locally" in trace["error_message"]


@pytest.mark.parametrize("version_tag", ["v1-baseline", "v2-full-agent"])
async def test_live_eval_runner_links_judge_and_agent(local_env, version_tag):
    api, headers, factory, graph, llm, *_ = local_env
    async with factory() as session:
        run = await run_evaluation(
            session, name="local", version_tag=version_tag, mode="live_qwen", limit=1, graph=graph, llm=llm,
        )
        result = await session.scalar(sa.select(EvalCaseResult).where(EvalCaseResult.run_id == run.id))
    response = await api.get(f"/api/evals/runs/{run.id}", headers=headers["admin"])
    assert response.status_code == 200, response.text
    assert response.json()["cases"][0]["trace_id"] == result.trace_id
    trace = await _detail(api, headers["admin"], result.trace_id)
    assert (trace["source"], trace["eval_run_id"], trace["eval_case_result_id"]) == ("eval", run.id, result.id)
    assert {"case_id", "domain", "version_tag", "expected_route", "actual_route"} <= trace["metadata_json"].keys()
    stages = [item["stage"] for item in trace["observations"] if item["obs_type"] == "generation"]
    assert stages == (["eval:baseline", "eval:judge"] if version_tag == "v1-baseline" else ["planner", "eval:judge"])


async def test_live_eval_worker_links_failed_case(local_env):
    api, headers, factory, graph, _, coord, *_ = local_env
    case = load_golden_set()[0]
    async with factory.begin() as session:
        run = EvalRun(
            name="worker", version_tag="v1-baseline", mode="live_qwen", status="queued", total_cases=1,
            rubric_version="v1", rubric_sha256="fixture",
        )
        session.add(run)

    async def upstream(request):
        return _stream_response() if json.loads(request.content)["stream"] else httpx.Response(400, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        llm = QwenLLMClient(api_key=secrets.token_urlsafe(12), client=client)
        outcome = await EvalRunWorker().execute_run(
            run.id, [case], version_tag=run.version_tag, mode=run.mode, concurrency=1, actor_user_id=None,
            session_factory=factory, coordination=coord, graph=graph, llm=llm,
        )
    assert outcome["status"] == "completed"
    async with factory() as session:
        row = await session.scalar(sa.select(EvalCaseResult).where(EvalCaseResult.run_id == run.id))
    trace = await _detail(api, headers["admin"], row.trace_id)
    assert trace["status"] == "error" and trace["eval_case_result_id"] == row.id
    assert any(item["stage"] == "eval:judge" and item["status"] == "error" for item in trace["observations"])


async def test_policies_summary_search_cleanup_and_rbac(local_env):
    api, headers, factory, *_ = local_env
    for role in ("advisor", "compliance"):
        for method, path in (("GET", ""), ("GET", "/summary"), ("GET", "/missing"), ("POST", "/cleanup")):
            assert (await api.request(method, f"/api/traces{path}", headers=headers[role])).status_code == 403
        for key, value in (("trace_capture_payloads", False), ("trace_retention_days", 2)):
            assert (await api.put(f"/api/policies/{key}", headers=headers[role], json={"value": value})).status_code == 403
    admin = headers["admin"]
    assert (await api.get("/api/traces/missing", headers=admin)).status_code == 404
    for key, value in (("trace_capture_payloads", 0), ("trace_capture_payloads", "false"), ("trace_retention_days", True)):
        assert (await api.put(f"/api/policies/{key}", headers=admin, json={"value": value})).status_code == 422
    for key, value in (("trace_capture_payloads", False), ("trace_retention_days", 2)):
        updated = await api.put(f"/api/policies/{key}", headers=admin, json={"value": value})
        assert updated.status_code == 200 and updated.json()["value"] == value

    chat = await api.post("/api/chat", headers=admin, json={"message": "trace searchable 100%"})
    assert chat.status_code == 200, chat.text
    trace = await _detail(api, admin, chat.json()["trace_id"])
    assert trace["metadata_json"]["capture_payloads"] is False
    generation = next(item for item in trace["observations"] if item["obs_type"] == "generation")
    assert generation["input_json"] is None and generation["output_json"] is None
    assert generation["model"] == settings.qwen_planner_model and generation["duration_ms"] >= 0
    assert (generation["prompt_tokens"], generation["completion_tokens"], generation["cached_tokens"]) == (12, 5, 3)
    assert trace["cache_hit_rate"] == 0.25 and trace["llm_call_count"] == 1
    now = datetime.now(timezone.utc)
    async with factory.begin() as session:
        session.add_all([
            AgentTrace(trace_id="old", source="eval", status="completed", name="old", started_at=now, created_at=now - timedelta(days=3)),
            AgentTrace(trace_id="failure", source="chat_stream", status="error", name="failure", started_at=now,
                       created_at=now, fallback_count=1, total_latency_ms=550, models_used_json=["fallback-model"]),
            AgentObservation(trace_id="old", observation_id="old-item", obs_type="event", name="old", started_at=now),
        ])
    found = await api.get("/api/traces", headers=admin, params={
        "source": "chat", "status": "completed", "user_role": "admin", "model": generation["model"],
        "has_guard_flags": True, "has_error": False, "has_fallback": False, "search": "100%", "limit": 1,
    })
    assert found.status_code == 200, found.text
    assert found.json()["total"] == 1 and found.json()["items"][0]["trace_id"] == trace["trace_id"]
    partial = await api.get("/api/traces", headers=admin, params={"model": "fallback", "min_latency_ms": 500})
    assert partial.json()["total"] == 0
    failure = await api.get("/api/traces", headers=admin, params={"has_error": True, "has_fallback": True, "min_latency_ms": 550})
    assert [item["trace_id"] for item in failure.json()["items"]] == ["failure"]
    summary = (await api.get("/api/traces/summary?days=0", headers=admin)).json()
    assert (summary["total_traces"], summary["error_rate"], summary["fallback_rate"], summary["cache_hit_rate"]) == (2, 0.5, 0.5, 0.25)
    assert summary["by_source"] == {"chat": 1, "chat_stream": 1}
    assert summary["by_model"] == {generation["model"]: 1, "fallback-model": 1}
    assert summary["total_completion_tokens"] == 5 and summary["total_cached_tokens"] == 3
    assert len(summary["daily_series"]) == 1 and summary["daily_series"][0]["error_count"] == 1
    assert summary["p95_latency_ms"] >= summary["p50_latency_ms"]

    cleanup = await api.post("/api/traces/cleanup", headers=admin)
    assert cleanup.status_code == 200, cleanup.text
    assert cleanup.json() == {"deleted_traces": 1, "deleted_observations": 1, "retention_days": 2}
    assert (await api.get("/api/traces/old", headers=admin)).status_code == 404
    async with factory() as session:
        assert await session.scalar(sa.select(AgentObservation).where(AgentObservation.trace_id == "old")) is None
        audit = await session.scalar(sa.select(AuditLog).where(AuditLog.action == "cleanup_traces"))
        assert audit.details == cleanup.json()
    clamped = await api.post("/api/traces/cleanup?days=1000", headers=admin)
    assert clamped.json()["retention_days"] == 365


async def test_observability_write_failure_keeps_chat_and_eval_transactions_valid(local_env, caplog):
    api, headers, factory, graph, llm, *_ = local_env
    async with factory.begin() as session:
        await session.execute(sa.text("DROP TABLE agent_observations"))

    chat = await api.post("/api/chat", headers=headers["admin"], json={"message": "chat survives"})
    assert chat.status_code == 200, chat.text
    async with factory() as session:
        message = await session.get(ChatMessage, chat.json()["message_id"])
        assert message.content == "本地回复 "
        run = await run_evaluation(
            session, name="survives", version_tag="v1-baseline", mode="live_qwen", limit=1, graph=graph, llm=llm,
        )
        assert run.status == "completed"
        row = await session.scalar(sa.select(EvalCaseResult).where(EvalCaseResult.run_id == run.id))
        assert row.agent_answer == "本地流式回复" and row.trace_id
        assert await session.scalar(sa.select(sa.func.count()).select_from(AgentTrace)) == 0
    assert caplog.text.count("Could not persist trace") == 2
