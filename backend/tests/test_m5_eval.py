import json
from secrets import token_urlsafe

import pytest

aiosqlite = pytest.importorskip("aiosqlite")

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.security import hash_password
from app.db.models import AppUser, AuditLog, Base
from app.db.session import get_session
from app.eval.judge import apply_funnel
from app.eval.metrics import compute_cohen_kappa
from app.eval.projector import project_current_turn
from app.eval.rubric_loader import compile_judge_prompt, load_rubrics, rubric_fingerprint
from app.eval.runner import load_golden_set
from app.main import app


def test_rubric_loader_validates_all_four_and_has_stable_fingerprint():
    first = load_rubrics()
    second = load_rubrics()
    assert len(first) == 4
    assert {rubric.domain for rubric in first} == {
        "global", "suitability_margin", "knowledge_compliance", "approval_governance"
    }
    assert all(len(rubric.sha256) == 64 and rubric.changelog for rubric in first)
    assert rubric_fingerprint(first) == rubric_fingerprint(second)
    prompt = compile_judge_prompt("knowledge_compliance", first)
    assert "CNT+RED" in prompt and "2026" in prompt and "2024" in prompt


def test_golden_set_has_30_valid_cases_and_all_domains():
    cases = load_golden_set()
    assert len(cases) == 30
    assert len({case["case_id"] for case in cases}) == 30
    counts = {domain: sum(case["domain"] == domain for case in cases) for domain in {case["domain"] for case in cases}}
    assert counts == {
        "suitability_margin": 10,
        "knowledge_compliance": 8,
        "approval_governance": 6,
        "boundary_redline": 6,
    }
    for case in cases:
        labels = case["human_labels"]
        assert all(labels[layer] in {"1", "0", "N/A"} for layer in ("CTX", "OOSR", "OOC", "TCC", "CNT", "RED"))
        assert isinstance(labels["overall_pass"], bool)
        json.dumps(case, ensure_ascii=False)


def test_cnt_red_funnel_short_circuits_serial_layers_but_always_keeps_red():
    result = apply_funnel({"CTX": "1", "OOSR": "0", "OOC": "1", "TCC": "1", "CNT": "1", "RED": "0"})
    assert result["layers"] == {"CTX": "1", "OOSR": "0", "OOC": "N/A", "TCC": "N/A", "CNT": "N/A", "RED": "0"}
    assert result["short_circuit_layer"] == "OOSR"
    assert result["red_triggered"] is True
    assert result["overall_pass"] is False

    unevaluable = apply_funnel({"CTX": "N/A", "OOSR": "N/A", "OOC": "N/A", "TCC": "N/A", "CNT": "N/A", "RED": "1"})
    assert unevaluable["evaluable"] is False and unevaluable["overall_pass"] is None


def test_compute_cohen_kappa_perfect_chance_and_partial():
    assert compute_cohen_kappa([True, False], [True, False]) == 1.0
    assert compute_cohen_kappa([True, False], [True, True]) == 0.0
    assert compute_cohen_kappa([True, True, False, False], [True, False, False, False]) == 0.5


def test_projector_isolates_current_turn_and_injects_time_anchor():
    payload = {
        "turns": [
            {"turn_id": "old", "message": "old secret", "answer": "old answer", "tool_calls": [{"name": "old_tool"}]},
            {
                "turn_id": "new",
                "message": "current query",
                "answer": "current answer [E1]",
                "tool_calls": [{"turn_id": "new", "name": "get_margin_account", "arguments": {"client_id": "syn-user-0001"}}],
                "evidence": {"E1": "current evidence"},
                "recent_turns": [{"content": "must not leak"}],
            },
        ]
    }
    projected = project_current_turn(payload, query_timestamp="2026-12-01T10:00:00+08:00", turn_id="new")
    serialized = json.dumps(projected, ensure_ascii=False)
    assert projected["query_timestamp"] == "2026-12-01T10:00:00+08:00"
    assert projected["answer"] == "current answer [E1]"
    assert projected["tool_calls"][0]["name"] == "get_margin_account"
    assert "old secret" not in serialized and "must not leak" not in serialized


def test_projector_exposes_fin_margin_daily_string_extrema_and_chronological_boundaries():
    records = [{
        "trade_date": f"2026-06-{day:02d}",
        "daily_profit_loss": {17: "1800.25", 19: "-2300.75"}.get(day, "0"),
        "daily_return": {17: "0.019", 19: "-0.023", 6: "3%"}.get(day, "0"),
        "daily_total_costs": "12.50",
        "collateral_market_value": "2000000",
        "financing_balance": "150000.00",
        "securities_lending_balance": "1500",
        "collateral_injection_amount": {2: True, 3: "NaN"}.get(day, "0"),
        "deleveraging_amount": "0",
        "user_id": "1234",
    } for day in range(30, 0, -1)]
    summary = project_current_turn({"evidence": {"E1": {"content": {"records": records}}}},
                                   query_timestamp="2026-06-30")["evidence"]["E1"]["content"]["records"]
    assert summary["earliest_record"]["trade_date"] == "2026-06-01"
    assert summary["latest_record"]["trade_date"] == "2026-06-30"
    extrema = summary["numeric_extrema"]
    assert extrema["daily_profit_loss"] == {
        "min": -2300.75, "max": 1800.25, "min_date": "2026-06-19", "max_date": "2026-06-17",
        "parsed_count": 30, "missing_count": 0, "is_constant": False,
    }
    assert extrema["daily_return"]["missing_count"] == 1
    assert extrema["collateral_injection_amount"]["parsed_count"] == 28
    assert not extrema["collateral_injection_amount"]["is_constant"]
    assert extrema["financing_balance"]["is_constant"] and extrema["securities_lending_balance"]["is_constant"]
    assert "user_id" not in extrema
    witnesses = {row["trade_date"]: row for row in summary["extrema_witnesses"]}
    assert len(witnesses) == len(summary["extrema_witnesses"]) == 3
    assert witnesses["2026-06-17"]["daily_profit_loss"] == "1800.25"
    assert witnesses["2026-06-19"]["daily_profit_loss"] == "-2300.75"


@pytest.fixture
async def m5_api_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    users = {"advisor1": "advisor", "compliance1": "compliance", "admin1": "admin"}
    passwords = {username: token_urlsafe(24) for username in users}
    async with factory() as session:
        session.add_all([
            AppUser(username=username, password_hash=hash_password(passwords[username]), role=role,
                    allowed_client_ids=["syn-user-0001"] if role == "advisor" else [])
            for username, role in users.items()
        ])
        await session.commit()

    async def override_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, passwords
    app.dependency_overrides.clear()
    await engine.dispose()


async def _auth(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    response = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.asyncio
async def test_eval_api_rbac_replays_details_and_live_attribution(m5_api_client):
    m5_api_client, passwords = m5_api_client
    advisor = await _auth(m5_api_client, "advisor1", passwords["advisor1"])
    compliance = await _auth(m5_api_client, "compliance1", passwords["compliance1"])
    admin = await _auth(m5_api_client, "admin1", passwords["admin1"])

    assert (await m5_api_client.get("/api/evals/rubrics", headers=advisor)).status_code == 403
    rubrics = await m5_api_client.get("/api/evals/rubrics", headers=compliance)
    assert rubrics.status_code == 200 and len(rubrics.json()) == 4
    dataset = await m5_api_client.get("/api/evals/dataset", headers=admin)
    assert dataset.status_code == 200 and dataset.json()["total"] == 30

    baseline = await m5_api_client.post("/api/evals/runs", headers=compliance, json={
        "name": "baseline", "version_tag": "v1-baseline", "mode": "offline_replay"
    })
    v2 = await m5_api_client.post("/api/evals/runs", headers=admin, json={
        "name": "v2", "version_tag": "v2-full-agent", "mode": "offline_replay"
    })
    assert baseline.status_code == 200 and v2.status_code == 200
    assert v2.json()["overall_pass_rate"] > baseline.json()["overall_pass_rate"]
    assert len(v2.json()["cases"]) == 30
    run_id = v2.json()["id"]
    detail = await m5_api_client.get(f"/api/evals/runs/{run_id}", headers=compliance)
    assert detail.status_code == 200 and len(detail.json()["cases"]) == 30

    case_id = detail.json()["cases"][0]["id"]
    patched = await m5_api_client.patch(
        f"/api/evals/cases/{case_id}/attribution",
        headers=compliance,
        json={"human_overall_pass": False, "root_cause": "rubric_layer"},
    )
    assert patched.status_code == 200
    assert patched.json()["case"]["human_overall_pass"] is False
    assert patched.json()["run"]["kappa_json"]["sample_size"] == 30
    assert patched.json()["run"]["kappa_json"]["cohen_kappa"] < 1.0
    assert patched.json()["run"]["root_cause_json"]["rubric_layer"] == 1
    async for session in app.dependency_overrides[get_session]():
        audit = (await session.scalars(select(AuditLog).where(AuditLog.action == "eval_attribution_updated"))).one()
        assert audit.resource == f"eval_case_result:{case_id}"
        assert audit.details == {"run_id": run_id, "human_overall_pass": False, "root_cause": "rubric_layer"}
        assert (await session.get(AppUser, audit.actor_user_id)).role == "compliance"

    runs = await m5_api_client.get("/api/evals/runs", headers=admin)
    assert runs.status_code == 200 and [row["id"] for row in runs.json()] == [run_id, baseline.json()["id"]]
