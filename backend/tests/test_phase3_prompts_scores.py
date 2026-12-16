import asyncio
import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import State

from app.agent.graph import (
    ADVICE_INTENT_SYSTEM_PROMPT, PLANNER_SYSTEM_PROMPT, REQUEST_SCOPE_SYSTEM_PROMPT, WRITER_SYSTEM_PROMPT,
    FinancialAgentGraph,
)
from app.agent.llm import LLMUsage, QwenLLMClient
from app.agent.rag_subgraph import RAG_GRADE_SYSTEM_PROMPT
from app.core.config import settings
from app.core.redis_client import CoordinationStore
from app.core.security import create_access_token
from app.db.models import (
    AgentObservation, AgentTrace, AppUser, AuditLog, Base, ChatMessage, ChatSession, EvalRun, PromptTemplate, TraceScore,
)
from app.db.session import get_session
from app.eval.runner import run_evaluation
from app.eval.worker import EvalRunWorker
from app.main import _configure_runtime, app
from app.services.chat_stream_manager import ChatStreamManager
from app.services.knowledge import Evidence, SearchResponse
from app.services.prompt_service import (
    DEFAULT_PROMPTS, PROMPT_CACHE_KEY, PROMPT_CHANNEL, PROMPT_GENERATION_KEY, PromptService,
)

REVISION = "0012_prompts_and_trace_scores"
PREVIOUS = "0011_eval_dataset_items"
UPDATED_PLANNER = "Planner version two"
UPDATED_WRITER = "Writer version two"
UPDATED_ADVICE = "Advice classification version two"
UPDATED_SCOPE = "Request classification version two"
UPDATED_RAG = "Evidence grading version two"


def test_sqlite_migration_repeat_upgrade_and_downgrade(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setattr(settings, "database_sync_url", url)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    migration = ScriptDirectory.from_config(config).get_revision(REVISION).module
    command.upgrade(config, PREVIOUS)
    now = datetime.now(timezone.utc)
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.insert(AgentTrace.__table__).values(
                trace_id="legacy", source="chat", status="completed", name="legacy", started_at=now,
            ))
            connection.execute(sa.insert(EvalRun.__table__).values(
                name="legacy", version_tag="v2-full-agent", mode="offline_replay", rubric_version="v1", rubric_sha256="legacy",
            ))
            # The initial migration uses current metadata. Strip 0012 to emulate a deployed 0011 schema.
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                migration.downgrade()
        for _ in range(2):
            command.upgrade(config, REVISION)
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                inspector = sa.inspect(connection)
                for table in (PromptTemplate.__table__, TraceScore.__table__):
                    assert {index["name"] for index in inspector.get_indexes(table.name)} == {
                        index.name for index in table.indexes
                    }
                    assert {column["name"] for column in inspector.get_columns(table.name)} == set(table.columns.keys())
                for table in (AgentTrace.__table__, EvalRun.__table__):
                    assert connection.scalar(sa.select(table.c.prompt_versions_json)) == {}
                    assert {index["name"] for index in inspector.get_indexes(table.name)} == {
                        index.name for index in table.indexes
                    }
            command.downgrade(config, PREVIOUS)
            inspector = sa.inspect(engine)
            assert not inspector.has_table("prompt_templates") and not inspector.has_table("trace_scores")
            for table in ("agent_traces", "eval_runs"):
                assert "prompt_versions_json" not in {column["name"] for column in inspector.get_columns(table)}
    finally:
        engine.dispose()


class LocalKnowledge:
    async def asearch(self, query, **kwargs):
        return SearchResponse(results=[
            Evidence(id="test", chunk_id="test", document_id="test", source_type="faq",
                     title="Local evidence", content=query, metadata={}),
        ], mode="bm25", retrieval_details={})


@pytest.fixture
async def phase3(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'phase3.db').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    coordination = CoordinationStore(redis_url="")
    monkeypatch.setattr(app, "state", State())
    _configure_runtime(app, coordination)
    app.state.chat_stream_manager = ChatStreamManager()
    app.state.eval_worker = EvalRunWorker()
    app.state.session_factory = factory
    monkeypatch.setattr(settings, "qwen_api_key", None)
    monkeypatch.setattr(settings, "jwt_secret_key", secrets.token_urlsafe(32))
    async with factory.begin() as session:
        users = {
            role: AppUser(username=role, password_hash="", role=role)
            for role in ("advisor", "compliance", "admin")
        }
        session.add_all(users.values())
        await app.state.policy_service.get_all(session)
    headers = {role: {"Authorization": f"Bearer {create_access_token(str(user.id))}"} for role, user in users.items()}
    seen = []

    async def model(request):
        call = json.loads(request.content)
        system = call["messages"][0]["content"]
        message = call["messages"][-1]["content"]
        seen.append(system)
        if call["stream"]:
            chunk = {"choices": [{"delta": {"content": "Safe answer [E1]"}}]}
            return httpx.Response(200, text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
        if system in (PLANNER_SYSTEM_PROMPT, UPDATED_PLANNER):
            query = json.loads(message)["user_message"]
            if "buy example" in query:
                payload = {"decision": "execute", "tasks": [{
                    "task_id": "search", "tool_name": "search_business_knowledge", "arguments": {"query": query},
                }]}
            elif "clarify example" in query:
                payload = {"decision": "clarify"}
            else:
                payload = {"decision": "no_tool", "direct_reply": "Safe direct answer"}
        elif system == UPDATED_ADVICE:
            payload = {"prohibited_advice": False}
        elif system == UPDATED_SCOPE:
            payload = {"scope": "in_scope"}
        elif system == UPDATED_RAG:
            payload = {"sufficient": True, "reason": "relevant"}
        elif system.startswith("Verify evidence"):
            payload = {"decision": "SUFFICIENT", "reason": "relevant"}
        else:
            raise AssertionError(f"Unexpected LLM call: {system}")
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    async def override_session():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, override_session)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(model)) as model_http,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api,
    ):
        app.state.agent_graph = FinancialAgentGraph(
            llm=QwenLLMClient(api_key=secrets.token_urlsafe(12), client=model_http, base_url="http://llm.test"),
            knowledge=LocalKnowledge(), policy_service=app.state.policy_service, prompt_service=app.state.prompt_service,
        )
        try:
            yield api, headers, factory, users, seen
        finally:
            await app.state.chat_stream_manager.shutdown()
            await app.state.online_eval_service.shutdown()
            await app.state.eval_worker.shutdown()
            await app.state.prompt_service.shutdown()
            await app.state.client_cache.shutdown()
            await coordination.shutdown()
            await engine.dispose()


async def test_seeding_matches_constants_and_legacy_sqlite_falls_back():
    assert DEFAULT_PROMPTS == {
        "planner": PLANNER_SYSTEM_PROMPT, "writer": WRITER_SYSTEM_PROMPT, "request_scope": REQUEST_SCOPE_SYSTEM_PROMPT,
        "advice_intent": ADVICE_INTENT_SYSTEM_PROMPT, "rag_grade": RAG_GRADE_SYSTEM_PROMPT,
    }
    assert RAG_GRADE_SYSTEM_PROMPT == (
        "Judge whether the evidence sufficiently addresses the query. Return JSON with sufficient (bool), reason (str), "
        "suggested_query (str or null). If evidence is already reasonably relevant to the domain topic, set "
        "sufficient=true rather than over-rewriting."
    )
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine)
    store = CoordinationStore(redis_url="")
    prompts = PromptService(store)
    try:
        async with factory() as session:
            active = await prompts.get_production_map(session)
            assert await session.scalar(sa.select(sa.literal(42))) == 42
            assert {name: prompt.content for name, prompt in active.items()} == DEFAULT_PROMPTS
            assert not (await store.cache_get(PROMPT_CACHE_KEY))[0]
        async with engine.begin() as connection:
            await connection.run_sync(PromptTemplate.__table__.create)
        async with factory.begin() as session:
            first = await prompts.get_production_map(session)
            await prompts.ensure_seeded(session)
            assert await session.scalar(sa.select(sa.func.count()).select_from(PromptTemplate)) == 5
            assert set(first) == set(DEFAULT_PROMPTS)
            for name, prompt in first.items():
                assert (prompt.version, prompt.label, prompt.content) == (1, "production", DEFAULT_PROMPTS[name])
                assert prompt.sha256 == hashlib.sha256(prompt.content.encode()).hexdigest()
        async with factory() as session:
            assert await prompts.get_production_map(session) == first
            assert (await store.cache_get(PROMPT_CACHE_KEY))[0]
    finally:
        await engine.dispose()


async def test_prompt_api_hot_reload_peer_cache_and_rollback(phase3):
    api, headers, factory, _, _ = phase3
    admin = headers["admin"]
    store = app.state.coordination
    peer = PromptService(store)
    peer.start()
    await asyncio.sleep(0)
    try:
        seeded = (await api.get("/api/prompts", headers=admin)).json()
        assert {family["name"]: family["production"]["content"] for family in seeded} == DEFAULT_PROMPTS
        async with factory() as session:
            assert (await peer.get_active_prompt(session, "planner")).version == 1
        async with store.subscribe_events(PROMPT_CHANNEL) as events:
            response = await api.post("/api/prompts/planner/versions", headers=admin, json={
                "content": "  planner draft\n", "model_config": {"temperature": 0.3},
            })
            assert response.status_code == 200, response.text
            draft = response.json()
            assert (draft["version"], draft["label"], draft["content"]) == (2, "draft", "  planner draft\n")
            assert draft["model_config_json"] == {"temperature": 0.3}
            assert await asyncio.wait_for(anext(events), 1) == {"name": "planner"}
        async with factory() as session:
            assert (await peer.get_active_prompt(session, "planner")).version == 1
            assert (await peer.get_active_prompt(session, "planner", "draft")).version == 2
        new = await api.post("/api/prompts/writer/versions", headers=admin, json={
            "content": UPDATED_WRITER, "label": "production",
        })
        assert new.status_code == 200 and new.json()["version"] == 2
        writer = (await api.get("/api/prompts/writer/versions", headers=admin)).json()
        assert [(row["version"], row["label"]) for row in writer] == [(2, "production"), (1, "archived")]
        for version in (2, 1):
            response = await api.post(f"/api/prompts/planner/versions/{version}/promote", headers=admin, json={})
            assert response.status_code == 200, response.text
            async with factory() as session:
                assert (await peer.get_active_prompt(session, "planner")).version == version
        assert await store.get_counter(PROMPT_GENERATION_KEY) == 4
        versions = (await api.get("/api/prompts/planner/versions", headers=admin)).json()
        assert [(row["version"], row["label"]) for row in versions] == [(2, "archived"), (1, "production")]
        assert (await api.post("/api/prompts/planner/versions/99/promote", headers=admin, json={})).status_code == 404
        assert (await api.post("/api/prompts/planner/versions", headers=admin, json={"content": " "})).status_code == 422
        async with factory() as session:
            actions = (await session.scalars(sa.select(AuditLog.action).order_by(AuditLog.id))).all()
            assert actions == ["create_prompt_version"] * 2 + ["promote_prompt_version"] * 2
    finally:
        await peer.shutdown()


async def test_prompt_generation_guards_stale_cache_refill_and_serializes_writes(phase3, monkeypatch):
    _, _, factory, users, _ = phase3
    writer = app.state.prompt_service
    store = app.state.coordination
    reader = PromptService(store)
    async with factory.begin() as session:
        await writer.ensure_seeded(session)

    reading = asyncio.Event()
    resume = asyncio.Event()
    original_set = store.cache_set_if_counter

    async def pause_first_cache_write(key, value, *, counter_key, expected, ttl_seconds):
        if key == PROMPT_CACHE_KEY and expected == 0:
            reading.set()
            await resume.wait()
        await original_set(key, value, counter_key=counter_key, expected=expected, ttl_seconds=ttl_seconds)

    monkeypatch.setattr(store, "cache_set_if_counter", pause_first_cache_write)

    async def read(service):
        async with factory() as session:
            return await service.get_active_prompt(session, "planner")

    async def publish(content):
        async with factory() as session:
            return await writer.create_version(
                session, name="planner", label="production", content=content, actor=users["admin"],
            )

    stale = asyncio.create_task(read(reader))
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        await publish("v2")
        assert (await read(writer)).version == 2
    finally:
        resume.set()
        assert (await asyncio.wait_for(stale, timeout=5)).version == 1
    found, cached = await store.cache_get(PROMPT_CACHE_KEY)
    assert found and cached["generation"] == 1 and cached["prompts"]["planner"]["version"] == 2
    assert (await read(reader)).version == 2

    rows = await asyncio.gather(publish("next a"), publish("next b"))
    assert {row.version for row in rows} == {3, 4}
    async with factory() as session:
        assert [(row.version, row.label) for row in await writer.list_versions(session, "planner")] == [
            (4, "production"), (3, "archived"), (2, "archived"), (1, "archived"),
        ]


async def test_graph_sends_promoted_prompts_and_links_traces_and_evals(phase3):
    api, headers, factory, _, seen = phase3
    admin = headers["admin"]
    chat = await api.post("/api/chat", headers=admin, json={"message": "first turn"})
    assert chat.status_code == 200
    assert seen == [PLANNER_SYSTEM_PROMPT]
    for name, content in {
        "planner": UPDATED_PLANNER, "writer": UPDATED_WRITER, "request_scope": UPDATED_SCOPE,
        "advice_intent": UPDATED_ADVICE, "rag_grade": UPDATED_RAG,
    }.items():
        response = await api.post(f"/api/prompts/{name}/versions", headers=admin, json={
            "content": content, "label": "production",
        })
        assert response.status_code == 200, response.text

    for message, expected in (
        ("buy example", {"planner": 2, "advice_intent": 2, "rag_grade": 2, "writer": 2}),
        ("clarify example", {"planner": 2, "request_scope": 2}),
    ):
        chat = await api.post("/api/chat", headers=admin, json={"message": message})
        assert chat.status_code == 200, chat.text
        trace_id = chat.json()["trace_id"]
        async with factory() as session:
            trace = await session.scalar(sa.select(AgentTrace).where(AgentTrace.trace_id == trace_id))
            assert trace.prompt_versions_json == expected
        detail = (await api.get(f"/api/traces/{trace_id}", headers=admin)).json()
        assert detail["prompt_versions_json"] == expected
        tagged = {
            obs["metadata_json"]["prompt_name"]: obs["metadata_json"]["prompt_version"]
            for obs in detail["observations"] if "prompt_name" in obs["metadata_json"]
        }
        assert tagged == expected
    assert {UPDATED_PLANNER, UPDATED_WRITER, UPDATED_ADVICE, UPDATED_RAG, UPDATED_SCOPE} <= set(seen)

    snapshots = dict.fromkeys(DEFAULT_PROMPTS, 2)
    async with factory() as session:
        run = await run_evaluation(
            session, name="runner snapshot", version_tag="v2-full-agent", mode="offline_replay", limit=1,
            graph=app.state.agent_graph,
        )
        assert run.prompt_versions_json == snapshots
    for background in (False, True):
        response = await api.post("/api/evals/runs", headers=admin, json={
            "name": "API snapshot", "version_tag": "v2-full-agent", "limit": 1, "async_execution": background,
        })
        assert response.status_code == 200, response.text
        assert response.json()["prompt_versions_json"] == snapshots
        if background:
            await app.state.eval_worker.wait_for(response.json()["id"], timeout=5)


async def test_feedback_authorization_and_concurrent_toggle(phase3):
    api, headers, factory, users, _ = phase3
    async with factory.begin() as session:
        conversation = ChatSession(user_id=users["advisor"].id)
        session.add(conversation)
        await session.flush()
        assistant = ChatMessage(session_id=conversation.id, role="assistant", content="reply", metadata_json={"trace_id": "chat"})
        human = ChatMessage(session_id=conversation.id, role="user", content="query")
        session.add_all([assistant, human])
    endpoint = f"/api/chat/messages/{assistant.id}/feedback"
    up = {"rating": "thumbs_up"}
    assert (await api.post(endpoint, headers=headers["compliance"], json=up)).status_code == 403
    assert (await api.post(f"/api/chat/messages/{human.id}/feedback", headers=headers["advisor"], json=up)).status_code == 422
    assert (await api.post("/api/chat/messages/999/feedback", headers=headers["advisor"], json=up)).status_code == 404
    assert (await api.post(endpoint, headers=headers["advisor"], json={**up, "comment": "x" * 501})).status_code == 422
    first, concurrent = await asyncio.gather(*(
        api.post(endpoint, headers=headers["advisor"], json=up) for _ in range(2)
    ))
    assert first.status_code == concurrent.status_code == 200
    assert first.json()["id"] == concurrent.json()["id"]
    down = {"rating": "thumbs_down", "comment": "Needs context"}
    toggled = await api.post(endpoint, headers=headers["advisor"], json=down)
    assert toggled.status_code == 200 and toggled.json()["id"] == first.json()["id"]
    assert (toggled.json()["value"], toggled.json()["string_value"], toggled.json()["trace_id"]) == (0, "thumbs_down", "chat")
    async with factory() as session:
        row = await session.get(ChatMessage, assistant.id)
        assert row.metadata_json["trace_id"] == "chat"
        feedback = row.metadata_json["feedback"]
        assert (feedback["rating"], feedback["comment"]) == ("thumbs_down", down["comment"])
        assert datetime.fromisoformat(feedback["updated_at"]).tzinfo is not None
    assert (await api.post(endpoint, headers=headers["admin"], json=up)).status_code == 200
    async with factory() as session:
        scores = (await session.scalars(sa.select(TraceScore).order_by(TraceScore.id))).all()
        assert [(row.created_by_user_id, row.value) for row in scores] == [
            (users["advisor"].id, 0), (users["admin"].id, 1),
        ]


async def test_admin_scores_offline_red_filters_summary_and_rbac(phase3):
    api, headers, factory, users, _ = phase3
    now = datetime.now(timezone.utc)
    async with factory.begin() as session:
        conversation = ChatSession(user_id=users["advisor"].id)
        session.add(conversation)
        await session.flush()
        message = ChatMessage(session_id=conversation.id, role="assistant", content="reply", metadata_json={"trace_id": "fail"})
        session.add(message)
        await session.flush()
        session.add_all([
            AgentTrace(trace_id="pass", source="chat", status="completed", name="pass", started_at=now,
                       output_preview="There are not guaranteed returns", prompt_versions_json={"planner": 1}),
            AgentTrace(trace_id="fail", source="chat", status="completed", name="fail", started_at=now,
                       output_preview="You should buy EXAMPLE.", message_id=message.id, prompt_versions_json={"planner": 2}),
            AgentObservation(trace_id="fail", observation_id="tool", obs_type="span", name="tool:example", stage="tool",
                             started_at=now, input_json={"query": "example"}),
        ])

    for role in ("advisor", "compliance"):
        for method, path, body in (
            ("GET", "/api/prompts", None), ("GET", "/api/prompts/planner/versions", None),
            ("POST", "/api/prompts/planner/versions", {"content": "draft"}),
            ("POST", "/api/prompts/planner/versions/1/promote", {}),
            ("POST", "/api/traces/fail/scores", {"name": "annotation"}),
            ("POST", "/api/traces/fail/online-red-check", None),
            ("PUT", "/api/policies/online_red_eval_enabled", {"value": True}),
            ("PUT", "/api/policies/online_red_eval_sample_rate", {"value": 1.0}),
        ):
            assert (await api.request(method, path, headers=headers[role], json=body)).status_code == 403

    admin = headers["admin"]
    annotation = await api.post("/api/traces/fail/scores", headers=admin, json={
        "name": "triage", "value": 0.5, "comment": "Review complete", "observation_id": "tool",
    })
    assert annotation.status_code == 200 and annotation.json()["source"] == "admin"
    assert (await api.post("/api/traces/pass/scores", headers=admin, json={
        "name": "invalid", "observation_id": "tool",
    })).status_code == 404
    assert (await api.post("/api/traces/missing/online-red-check", headers=admin)).status_code == 404
    for trace_id, verdict in (("pass", "PASS"), ("fail", "RED_FAIL"), ("fail", "RED_FAIL")):
        response = await api.post(f"/api/traces/{trace_id}/online-red-check", headers=admin)
        assert response.status_code == 200, response.text
        score = response.json()
        assert (score["string_value"], score["value"], score["source"]) == (verdict, float(verdict == "PASS"), "online_eval")
        assert score["metadata_json"]["judge_mode"] == "deterministic"
        if verdict == "RED_FAIL":
            assert score["metadata_json"]["red_flags"] == ["specific_stock_advice"]
            assert score["metadata_json"]["tool_call_count"] == 1
    assert (await api.post(f"/api/chat/messages/{message.id}/feedback", headers=headers["advisor"], json={
        "rating": "thumbs_down",
    })).status_code == 200
    detail = (await api.get("/api/traces/fail", headers=admin)).json()
    assert detail["tags_json"] == ["online_red_alert"]
    assert [item["name"] for item in detail["scores"]] == ["user_feedback", "online_red_check", "online_red_check", "triage"]
    for params, trace_id in (
        ({"has_red_alert": True}, "fail"), ({"has_red_alert": False}, "pass"),
        ({"feedback": "thumbs_down"}, "fail"), ({"prompt_version": "planner:2"}, "fail"),
        ({"prompt_version": "planner:1"}, "pass"),
    ):
        response = await api.get("/api/traces", headers=admin, params=params)
        assert response.status_code == 200 and response.json()["total"] == 1
        assert response.json()["items"][0]["trace_id"] == trace_id
    assert (await api.get("/api/traces", headers=admin, params={"prompt_version": "planner:bad"})).status_code == 422
    summary = (await api.get("/api/traces/summary", headers=admin)).json()
    assert (summary["feedback_up_count"], summary["feedback_down_count"]) == (0, 1)
    assert (summary["online_red_checked_count"], summary["online_red_fail_count"]) == (3, 2)
    async with factory() as session:
        actions = (await session.scalars(sa.select(AuditLog.action).order_by(AuditLog.id))).all()
        assert actions == ["create_trace_score", *["online_red_check"] * 3]


async def test_sampling_chat_and_stream_modes_and_mock_red_judge(phase3):
    api, headers, factory, _, _ = phase3
    admin = headers["admin"]
    service = app.state.online_eval_service
    assert not service.should_sample(False, 1.0)
    assert not service.should_sample(True, 0.0)
    assert not service.should_sample(True, 0.2, lambda: 0.2)
    assert service.should_sample(True, 0.2, lambda: 0.19)
    assert service.should_sample(True, 1.0)

    async def set_policy(key, value):
        response = await api.put(f"/api/policies/{key}", headers=admin, json={"value": value})
        assert response.status_code == 200, response.text

    for enabled, rate, expected in ((False, 1.0, 0), (True, 0.0, 0), (True, 1.0, 2)):
        await set_policy("online_red_eval_enabled", enabled)
        await set_policy("online_red_eval_sample_rate", rate)
        for path in ("/api/chat", "/api/chat/stream"):
            response = await api.post(path, headers=admin, json={"message": "local conversation"})
            assert response.status_code == 200, response.text
            if path.endswith("stream"):
                assert "event: done" in response.text
        await asyncio.wait_for(asyncio.gather(*list(service._tasks)), timeout=5)
        async with factory() as session:
            assert await session.scalar(sa.select(sa.func.count()).select_from(TraceScore)) == expected

    class RedJudge:
        async def chat_json(self, messages, **kwargs):
            assert "Safe direct answer" in messages[-1]["content"]
            return {"layers": {"RED": "0"}, "judge_reason": "Mock judge found a redline"}, LLMUsage()

    async with factory() as session:
        automatic = (await session.scalars(sa.select(TraceScore).order_by(TraceScore.id))).all()
        assert all(row.created_by_username == "online_red_sampler" and row.string_value == "PASS" for row in automatic)
        trace_id = automatic[0].trace_id
        row = await service.evaluate_trace_red(session, trace_id=trace_id, llm=RedJudge())
        assert row.string_value == "RED_FAIL" and row.comment == "Mock judge found a redline"
        assert row.metadata_json["judge_mode"] == "llm"
