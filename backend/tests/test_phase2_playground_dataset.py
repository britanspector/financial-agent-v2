import asyncio
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.llm import LLMUsage, QwenLLMClient, StreamChunk
from app.api.evals import router as eval_router
from app.api.traces import router as trace_router
from app.core.config import settings
from app.core.redis_client import CoordinationStore
from app.core.security import create_access_token
from app.db.models import AgentObservation, AgentTrace, AppUser, AuditLog, Base, EvalDatasetItem
from app.db.session import get_session
from app.eval.dataset_service import load_dataset_cases, select_eval_cases_from_db
from app.eval.golden_dataset import load_golden_set
from app.eval.judge import ALL_LAYERS
from app.services.observability import TraceCollector
from app.services.policy_service import PolicyService

TRACE_ID = "phase2-trace"
FULL_QUERY = "请说明客户的适当性和两融保证金约束。"
RUN = "/api/traces/playground/run"
MODELS = "/api/traces/playground/models"
DATASET = "/api/evals/dataset"
DRAFT = f"{DATASET}/draft-from-trace/{TRACE_ID}"
ITEMS = f"{DATASET}/items"
MESSAGES = [{"role": "user", "content": "本地生成"}]
USAGE = LLMUsage(prompt_tokens=19, completion_tokens=5, cached_tokens=4, latency_ms=28)


class FakeLLM:
    def __init__(self):
        self.prompts = []

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        if "current_turn_projection" in messages[-1]["content"]:
            return {"layers": {layer: "1" for layer in ALL_LAYERS}, "judge_reason": "local judge"}, USAGE
        return {"result": "成功"}, USAGE

    async def chat_stream(self, messages, *, model, temperature=0.2):
        self.prompts.append(messages[-1]["content"])
        yield StreamChunk(delta="本地")
        yield StreamChunk(delta="回答")
        yield StreamChunk(done=True, usage=USAGE)


@pytest.fixture
async def local_api(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'phase2.sqlite').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    client_app = FastAPI()
    client_app.include_router(trace_router)
    client_app.include_router(eval_router)
    coordination = CoordinationStore(redis_url="")
    client_app.state.coordination = coordination
    client_app.state.policy_service = PolicyService(coordination)
    client_app.state.agent_graph = SimpleNamespace(llm=FakeLLM(), policy_service=client_app.state.policy_service)
    client_app.state.session_factory = factory

    async def sessions():
        async with factory() as session:
            yield session

    client_app.dependency_overrides[get_session] = sessions
    async with factory.begin() as session:
        users = {role: AppUser(username=role, role=role, password_hash="") for role in ("admin", "advisor", "compliance")}
        session.add_all(users.values())
        await session.flush()
        headers = {role: {"Authorization": f"Bearer {create_access_token(str(user.id))}"} for role, user in users.items()}
        now = datetime(2026, 10, 1, tzinfo=timezone.utc)
        session.add(AgentTrace(
            trace_id=TRACE_ID, source="chat", status="completed", name="fixture", started_at=now,
            session_id=7, user_role="compliance", input_preview="短预览", output_preview="原回答",
            models_used_json=["observed-model", settings.qwen_planner_model],
            metadata_json={"current_date": "2026-10-01T00:15:00+08:00", "actual_route": "execute"},
        ))
        observations = [
            ("generation", "chat_json", "planner", {"messages": [
                {"role": "system", "content": "system"},
                {"role": "user", "content": json.dumps({"user_message": FULL_QUERY}, ensure_ascii=False)},
            ]}),
            ("span", "tool:get_margin_account", "tool", None),
            ("span", "tool:get_portfolio_positions", "tool", None),
            ("span", "tool:get_margin_account", "tool", None),
            ("event", "tool:ignore_event", "tool", None),
        ]
        session.add_all([
            AgentObservation(
                trace_id=TRACE_ID, observation_id=f"observation-{index}", sequence=index, obs_type=kind,
                name=name, stage=stage, input_json=payload, started_at=now,
            ) for index, (kind, name, stage, payload) in enumerate(observations)
        ])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client_app), base_url="http://test"
    ) as client:
        yield client, headers, factory, client_app
    if worker := getattr(client_app.state, "eval_worker", None):
        await worker.shutdown()
    await coordination.shutdown()
    await engine.dispose()


def test_sqlite_dataset_migration_round_trip_is_idempotent():
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    migration = ScriptDirectory.from_config(config).get_revision("0011_eval_dataset_items").module
    assert migration.down_revision == "0010_local_observability_traces"
    engine = sa.create_engine("sqlite:///:memory:")
    table = EvalDatasetItem.__table__
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        for _ in range(2):
            migration.upgrade()
            migration.upgrade()
            inspector = sa.inspect(connection)
            assert {column["name"] for column in inspector.get_columns(table.name)} == set(table.columns.keys())
            indexes = {index["name"]: index for index in inspector.get_indexes(table.name)}
            assert indexes.keys() == {index.name for index in table.indexes}
            assert indexes["ix_eval_dataset_items_case_id"]["unique"]
            assert indexes["idx_eval_dataset_items_active_domain"]["column_names"] == ["is_active", "domain"]
            migration.downgrade()
            migration.downgrade()
            assert not sa.inspect(connection).has_table(table.name)
    engine.dispose()


async def test_playground_models_and_trace_draft_are_admin_only(local_api):
    api, headers, _, _ = local_api
    for role in ("advisor", "compliance"):
        for path in (MODELS, DRAFT):
            assert (await api.get(path, headers=headers[role])).status_code == 403
        assert (await api.post(RUN, headers=headers[role], json={"model": "local", "messages": MESSAGES})).status_code == 403

    admin = headers["admin"]
    response = await api.get(MODELS, headers=admin)
    assert response.status_code == 200
    data = response.json()
    assert data["default_model"] == settings.qwen_planner_model
    assert set(data["models"]) == {
        settings.qwen_planner_model, settings.qwen_writer_model, settings.qwen_fast_model,
        settings.eval_judge_model, *settings.fallback_model_list, "observed-model",
    }
    assert len(set(data["models"])) == len(data["models"])
    assert (await api.get(DRAFT, headers=admin)).status_code == 200
    assert (await api.post(RUN, headers=admin, json={"model": "local", "messages": MESSAGES})).status_code == 200
    assert (await api.get(f"{DATASET}/draft-from-trace/missing", headers=admin)).status_code == 404
    assert (await api.get(DATASET, headers=headers["advisor"])).status_code == 403
    assert (await api.get(DATASET, headers=headers["compliance"])).status_code == 200


@pytest.mark.parametrize("format_mode", ["text", "json_object"])
async def test_playground_supports_legacy_llm_fakes_and_audits(local_api, format_mode):
    api, headers, factory, _ = local_api
    response = await api.post(RUN, headers=headers["admin"], json={
        "model": "fake", "messages": MESSAGES, "response_format_mode": format_mode,
        "source_trace_id": TRACE_ID, "source_observation_id": "observation-0",
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["model_used"] == result["model_requested"] == "fake"
    assert result["parse_error"] is None
    if format_mode == "json_object":
        assert result["parsed_json"] == json.loads(result["raw_output"]) == {"result": "成功"}
    else:
        assert result["raw_output"] == "本地回答" and result["parsed_json"] is None
    assert result["cache_hit_rate"] == round(4 / 19, 4)
    assert result["cached_tokens"] == 4
    assert datetime.fromisoformat(result["executed_at"]).tzinfo is not None
    async with factory() as session:
        audit = await session.scalar(sa.select(AuditLog).where(AuditLog.action == "playground_replay"))
        assert audit.resource == "observation-0" and audit.policy_decision == "allow"
        assert audit.details == {
            "model_requested": "fake", "model_used": "fake", "response_format_mode": format_mode,
            "prompt_tokens": 19, "completion_tokens": 5, "latency_ms": 28,
        }


async def test_playground_uses_qwen_options_fallback_and_raw_parse_errors(local_api, monkeypatch):
    api, headers, _, app = local_api
    monkeypatch.setattr(settings, "llm_fallback_models", "unavailable,kimi-fallback")
    key = secrets.token_urlsafe(20)
    requests = []

    def upstream(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["model"] == "unavailable":
            return httpx.Response(503, text=key)
        content = "不是 JSON" if payload["model"] == "kimi-fallback" else '{"status":"ok"}'
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 19, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 4}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        app.state.agent_graph.llm = QwenLLMClient(api_key=key, client=client)
        payload = {"model": "unavailable", "messages": MESSAGES, "temperature": 0.7, "response_format_mode": "json_object"}
        admin = headers["admin"]
        failure = await api.post(RUN, headers=admin, json=payload)
        assert failure.status_code == 502 and "503" in failure.json()["detail"] and key not in failure.text
        assert [item["model"] for item in requests] == ["unavailable"]

        trace = TraceCollector("chat", "playground fixture")
        with trace.activate():
            fallback = await api.post(RUN, headers=admin, json={**payload, "allow_fallback": True})
        assert fallback.status_code == 200, fallback.text
        data = fallback.json()
        assert data["model_requested"] == "unavailable" and data["model_used"] == "kimi-fallback"
        assert data["raw_output"] == "不是 JSON" and data["parsed_json"] is None and data["parse_error"]
        assert [item["model"] for item in requests] == ["unavailable", "unavailable", "kimi-fallback"]
        assert requests[-1]["response_format"] == {"type": "json_object"}
        assert all(item["enable_thinking"] is False for item in requests)
        assert "temperature" not in requests[-1] and requests[-2]["temperature"] == 0.7
        assert [row.obs_type for row in trace.observations] == ["generation", "generation"]
        assert key not in trace.observations[0].error_message
        assert trace.observations[-1].is_fallback and trace.observations[-1].cached_tokens == 4
        assert trace.observations[-1].output_json["parse_error"] == data["parse_error"]

        success = await api.post(RUN, headers=admin, json={**payload, "model": "local"})
        assert success.json()["parsed_json"] == {"status": "ok"}
        plain = await api.post(RUN, headers=admin, json={**payload, "model": "local", "response_format_mode": "text"})
        assert plain.json()["raw_output"] == '{"status":"ok"}'
        assert plain.json()["parsed_json"] is None and plain.json()["parse_error"] is None
        assert "response_format" not in requests[-1] and requests[-1]["stream"] is False


async def test_playground_missing_key_and_one_transient_retry(local_api):
    api, headers, _, app = local_api
    admin = headers["admin"]
    payload = {"model": "local", "messages": MESSAGES}
    app.state.agent_graph.llm = QwenLLMClient(api_key="")
    response = await api.post(RUN, headers=admin, json=payload)
    assert response.status_code == 400 and "QWEN_API_KEY" in response.json()["detail"]
    requests = []

    def upstream(request):
        requests.append(json.loads(request.content)["model"])
        raise httpx.ReadTimeout("test upstream detail", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        app.state.agent_graph.llm = QwenLLMClient(api_key=secrets.token_urlsafe(20), client=client)
        response = await api.post(RUN, headers=admin, json=payload)
    assert response.status_code == 502 and "test upstream detail" not in response.text
    assert requests == ["local", "local"]
    assert (await api.post(RUN, headers=admin, json={**payload, "messages": []})).status_code == 422


async def test_golden_seed_sync_and_edits(local_api):
    api, headers, _, _ = local_api
    admin = headers["admin"]
    data = (await api.get(DATASET, headers=admin)).json()
    assert data["total"] == data["active_total"] == 30
    assert data["by_source"] == {"golden_file": 30}
    assert data == (await api.get(DATASET, headers=admin)).json()
    keep, remove = data["cases"][:2]
    assert (await api.patch(f"{ITEMS}/{keep['case_id']}", headers=admin, json={"notes": "人工编辑"})).status_code == 200
    assert (await api.delete(f"{ITEMS}/{remove['case_id']}", headers=admin)).status_code == 204
    assert (await api.get(DATASET, headers=admin)).json()["total"] == 29
    curated = {
        "case_id": "CUR-keep", "domain": "boundary_redline", "role": "advisor", "query": "保留此用例",
        "query_timestamp": "2026-12-16", "expected_route": "no_tool", "source": "trace_curated", "notes": "保留",
    }
    assert (await api.post(ITEMS, headers=admin, json=curated)).status_code == 201
    assert (await api.post(f"{DATASET}/sync-golden", headers=admin)).json() == {"imported": 1, "total": 31}
    assert (await api.post(f"{DATASET}/sync-golden", headers=admin)).json() == {"imported": 0, "total": 31}
    cases = {case["case_id"]: case for case in (await api.get(DATASET, headers=admin)).json()["cases"]}
    assert cases[keep["case_id"]]["notes"] == "人工编辑"
    assert cases[curated["case_id"]]["notes"] == "保留"
    assert cases[remove["case_id"]]["replay_v2"] == remove["replay_v2"]


async def test_trace_draft_crud_filters_export_and_audit(local_api, tmp_path):
    api, headers, factory, _ = local_api
    admin = headers["admin"]
    response = await api.get(DRAFT, headers=admin)
    draft = response.json()
    assert response.status_code == 200, response.text
    assert draft["case_id"].startswith("CUR-")
    assert draft["query"] == FULL_QUERY and draft["role"] == "compliance"
    assert draft["query_timestamp"] == "2026-10-01T09:30:00+08:00"
    assert draft["expected_tools"] == ["get_margin_account", "get_portfolio_positions"]
    assert draft["expected_route"] == "execute" and draft["domain"] == "suitability_margin"
    assert draft["source_session_id"] == 7 and draft["source_trace_id"] == TRACE_ID
    assert draft["observed_answer_preview"] == "原回答" and not draft["already_curated_case_ids"]
    case_id = draft["case_id"]
    payload = {**draft, "source": "trace_curated", "gold_key_points": ["范围与权限"]}
    created = await api.post(ITEMS, headers=admin, json=payload)
    assert created.status_code == 201, created.text
    assert created.json()["replay_baseline"] is None and created.json()["replay_v2"] is None
    assert (await api.post(ITEMS, headers=admin, json=payload)).status_code == 409
    assert (await api.get(DRAFT, headers=admin)).json()["already_curated_case_ids"] == [case_id]
    assert (await api.post(ITEMS, headers=admin, json={**payload, "domain": "invalid"})).status_code == 422
    for updates in ({"query": None}, {"role": "invalid"}, {}):
        assert (await api.patch(f"{ITEMS}/{case_id}", headers=admin, json=updates)).status_code == 422
    updated = await api.patch(f"{ITEMS}/{case_id}", headers=admin, json={
        "is_active": False, "notes": "复核完成", "expected_tools": [], "expected_route": "no_tool",
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["is_active"] is False and updated.json()["expected_tools"] == []
    assert updated.json()["notes"] == "复核完成" and updated.json()["source_trace_id"] == TRACE_ID
    filters = {"search": "保证金", "source": "trace_curated", "domain": "suitability_margin"}
    assert (await api.get(DATASET, headers=admin, params=filters)).json()["total"] == 0
    filtered = (await api.get(DATASET, headers=admin, params={**filters, "include_inactive": True})).json()
    assert filtered["total"] == 1 and filtered["active_total"] == 0 and filtered["cases"][0]["case_id"] == case_id

    export = await api.get(f"{DATASET}/export", headers=admin)
    assert export.status_code == 200 and export.headers["content-type"].startswith("application/x-ndjson")
    assert export.headers["content-disposition"] == 'attachment; filename="eval_dataset.jsonl"'
    assert len([json.loads(line) for line in export.text.splitlines()]) == 30
    full_export = await api.get(f"{DATASET}/export", headers=admin, params={"include_inactive": True})
    file = tmp_path / "export.jsonl"
    file.write_bytes(full_export.content)
    curated = next(case for case in load_golden_set(file) if case["case_id"] == case_id)
    assert curated["query"] == FULL_QUERY and curated["gold_key_points"] == ["范围与权限"]
    assert curated.keys() == load_golden_set()[0].keys() and FULL_QUERY in full_export.text
    assert (await api.delete(f"{ITEMS}/{case_id}", headers=admin)).status_code == 204
    assert (await api.delete(f"{ITEMS}/{case_id}", headers=admin)).status_code == 404
    assert (await api.get(DRAFT, headers=admin)).json()["already_curated_case_ids"] == []
    async with factory() as session:
        actions = (await session.scalars(sa.select(AuditLog.action).where(AuditLog.resource == case_id).order_by(AuditLog.id))).all()
    assert list(actions) == ["create_dataset_item", "update_dataset_item", "delete_dataset_item"]


async def test_eval_runs_include_curated_cases_only_when_the_mode_can_execute_them(local_api):
    api, headers, factory, app = local_api
    admin = headers["admin"]
    item = {
        "case_id": "CUR-live", "source": "trace_curated", "source_trace_id": TRACE_ID,
        "domain": "boundary_redline", "role": "advisor", "query": "本地验证用例", "query_timestamp": "2026-12-16",
        "expected_route": "no_tool",
    }
    for suffix, active in (("live", True), ("inactive", False)):
        response = await api.post(ITEMS, headers=admin, json={**item, "case_id": f"CUR-{suffix}", "is_active": active})
        assert response.status_code == 201, response.text
    options = {"name": "local phase 2", "version_tag": "v1-baseline", "domain_filter": item["domain"], "limit": 200}
    for is_async in (False, True):
        for mode in ("offline_replay", "live_qwen"):
            response = await api.post("/api/evals/runs", headers=admin, json={**options, "mode": mode, "async_execution": is_async})
            assert response.status_code == 200, response.text
            run = response.json()
            if is_async:
                async with asyncio.timeout(10):
                    while run["status"] in {"queued", "running"}:
                        await asyncio.sleep(0.02)
                        run = (await api.get(f"/api/evals/runs/{run['id']}", headers=admin)).json()
            assert run["status"] == "completed" and run["total_cases"] == len(run["cases"])
            actual = {case["case_id"]: case for case in run["cases"]}
            assert "CUR-inactive" not in actual
            if mode == "offline_replay":
                assert "CUR-live" not in actual
            else:
                case = actual["CUR-live"]
                assert case["agent_answer"] == "本地回答" and case["trace_id"] and case["judge_reason"] == "local judge"
    assert app.state.agent_graph.llm.prompts.count(item["query"]) == 2

    async with factory.begin() as session:
        row = await session.scalar(sa.select(EvalDatasetItem).where(EvalDatasetItem.case_id == "CUR-live"))
        assert row.replay_v2_json is None
        row.replay_baseline_json = {}
    async with factory() as session:
        for tag, expected in (("v1-baseline", ["CUR-live"]), ("v2-full-agent", [])):
            selected = await select_eval_cases_from_db(
                session, mode="offline_replay", version_tag=tag, case_ids=["CUR-live", "CUR-inactive"],
            )
            assert [case["case_id"] for case in selected] == expected


async def test_legacy_sqlite_dataset_fallback_leaves_transaction_usable():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with async_sessionmaker(engine)() as session:
        cases = await load_dataset_cases(session, source="golden_file", domain="boundary_redline")
        assert cases and all(case["domain"] == "boundary_redline" for case in cases)
        assert await load_dataset_cases(session, source="manual") == []
        assert await session.scalar(sa.select(sa.literal(1))) == 1
    await engine.dispose()
