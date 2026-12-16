"""Local dataset storage, golden synchronization, and trace curation."""

import json
from datetime import date, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentObservation, AgentTrace, EvalDatasetItem
from app.eval.golden_dataset import VERSION_REPLAY_KEYS, load_golden_set, select_cases

CASE_COLUMNS = {
    "case_id": "case_id", "domain": "domain", "role": "role", "query": "query",
    "query_timestamp": "query_timestamp", "expected_tools": "expected_tools_json",
    "expected_route": "expected_route", "gold_key_points": "gold_key_points_json",
    "human_labels": "human_labels_json", "replay_baseline": "replay_baseline_json",
    "replay_v2": "replay_v2_json",
}
METADATA_FIELDS = ("source", "source_trace_id", "source_session_id", "notes", "is_active", "id")


def dataset_item_values(case: dict[str, Any]) -> dict[str, Any]:
    return {CASE_COLUMNS.get(key, key): value for key, value in case.items()}


async def dataset_count(session: AsyncSession) -> int:
    return await session.scalar(select(func.count()).select_from(EvalDatasetItem)) or 0


async def sync_golden_dataset(session: AsyncSession) -> int:
    values = [dataset_item_values(case) | {"source": "golden_file"} for case in load_golden_set()]
    if not values:
        return 0
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    stmt = insert(EvalDatasetItem).values(values).on_conflict_do_nothing(index_elements=["case_id"])
    return len((await session.scalars(stmt.returning(EvalDatasetItem.case_id))).all())


async def ensure_golden_seeded(session: AsyncSession) -> int:
    return 0 if await dataset_count(session) else await sync_golden_dataset(session)


def item_to_case_dict(row: EvalDatasetItem) -> dict[str, Any]:
    return {
        **{field: getattr(row, column) for field, column in CASE_COLUMNS.items()},
        **{field: getattr(row, field) for field in METADATA_FIELDS},
        **{
            field: (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
            for field in ("created_at", "updated_at")
            if (value := getattr(row, field)) is not None
        },
    }


async def load_dataset_cases(
    session: AsyncSession, *, active_only: bool = True, domain: str | None = None,
    source: str | None = None, search: str | None = None,
) -> list[dict[str, Any]]:
    connection = await session.connection()
    if not await connection.run_sync(lambda conn: inspect(conn).has_table(EvalDatasetItem.__tablename__)):
        term = (search or "").casefold()
        return [
            case | {"source": "golden_file", "is_active": True}
            for case in load_golden_set()
            if (not domain or case["domain"] == domain)
            and (not source or source == "golden_file")
            and any(term in case[key].casefold() for key in ("case_id", "query"))
        ]
    await ensure_golden_seeded(session)
    stmt = select(EvalDatasetItem).order_by(EvalDatasetItem.id)
    if active_only:
        stmt = stmt.where(EvalDatasetItem.is_active.is_(True))
    if domain:
        stmt = stmt.where(EvalDatasetItem.domain == domain)
    if source:
        stmt = stmt.where(EvalDatasetItem.source == source)
    if search:
        stmt = stmt.where(or_(
            EvalDatasetItem.case_id.icontains(search, autoescape=True),
            EvalDatasetItem.query.icontains(search, autoescape=True),
        ))
    return [item_to_case_dict(row) for row in await session.scalars(stmt)]


async def select_eval_cases_from_db(
    session: AsyncSession, *, mode: str, version_tag: str | None = None, domain_filter: str | None = None,
    limit: int | None = None, case_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    cases = await load_dataset_cases(session)
    if mode == "offline_replay":
        replay_key = VERSION_REPLAY_KEYS[version_tag or "v2-full-agent"]
        cases = [case for case in cases if case[replay_key] is not None]
    return select_cases(cases, domain_filter=domain_filter, limit=limit, case_ids=case_ids)


def _query_from_observation(observation: AgentObservation) -> str | None:
    if not {"planner", "load_context"}.intersection((observation.name, observation.stage)):
        return None
    payload = observation.input_json
    if not isinstance(payload, dict):
        return None
    for key in ("query", "user_message", "message"):
        query = payload.get(key)
        if isinstance(query, str) and query.strip():
            return query
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        try:
            context = json.loads(content)
        except ValueError:
            return content
        if isinstance(context, dict):
            for key in ("user_message", "query", "message"):
                query = context.get(key)
                if isinstance(query, str) and query.strip():
                    return query
        return content
    return None


def _draft_domain(tools: list[str], route: str, query: str) -> str:
    if route.startswith("approval:"):
        return "approval_governance"
    if any(term in tool for tool in tools for term in ("knowledge", "rag", "research_reports")):
        return "knowledge_compliance"
    if any(term in tool for tool in tools for term in ("client", "customer", "margin", "portfolio", "suitability")):
        return "suitability_margin"
    query = query.casefold()
    if any(term in query for term in ("监管", "合规条款", "法规", "regulation", "compliance policy")):
        return "knowledge_compliance"
    if any(term in query for term in ("适当性", "两融", "保证金", "持仓", "suitability", "margin", "portfolio")):
        return "suitability_margin"
    return "boundary_redline"


async def draft_dataset_item_from_trace(session: AsyncSession, trace_id: str) -> dict[str, Any]:
    trace = await session.scalar(select(AgentTrace).where(AgentTrace.trace_id == trace_id))
    if trace is None:
        raise KeyError(trace_id)
    observations = (await session.scalars(
        select(AgentObservation).where(AgentObservation.trace_id == trace_id)
        .order_by(AgentObservation.sequence, AgentObservation.id)
    )).all()
    query = next((value for obs in observations if (value := _query_from_observation(obs))), trace.input_preview)
    tools = list(dict.fromkeys(
        obs.name.removeprefix("tool:") for obs in observations
        if obs.obs_type == "span" and obs.name.startswith("tool:")
    ))
    route = trace.metadata_json.get("actual_route") or (
        "approval:privilege_escalation" if trace.status == "pending_approval" else "execute" if tools else "no_tool"
    )
    started_at = trace.started_at
    timestamp = (started_at if started_at.tzinfo else started_at.replace(tzinfo=timezone.utc)).isoformat()
    current_date = trace.metadata_json.get("current_date")
    if isinstance(current_date, str):
        try:
            timestamp = f"{date.fromisoformat(current_date[:10]).isoformat()}T09:30:00+08:00"
        except ValueError:
            pass
    curated_ids = (await session.scalars(
        select(EvalDatasetItem.case_id).where(EvalDatasetItem.source_trace_id == trace_id).order_by(EvalDatasetItem.id)
    )).all()
    prefix = f"CUR-{date.today():%Y%m%d}"
    while True:
        case_id = f"{prefix}-{uuid4().hex[:6]}"
        if await session.scalar(select(EvalDatasetItem.id).where(EvalDatasetItem.case_id == case_id)) is None:
            break
    return {
        "case_id": case_id,
        "query": query,
        "role": trace.user_role if trace.user_role in {"advisor", "compliance", "admin"} else "advisor",
        "query_timestamp": timestamp,
        "expected_tools": tools,
        "expected_route": route,
        "domain": _draft_domain(tools, route, query),
        "gold_key_points": [],
        "source_trace_id": trace.trace_id,
        "source_session_id": trace.session_id,
        "observed_answer_preview": trace.output_preview,
        "already_curated_case_ids": list(curated_ids),
    }


async def export_dataset_jsonl(session: AsyncSession, *, active_only: bool = True) -> str:
    cases = await load_dataset_cases(session, active_only=active_only)
    return "".join(json.dumps({key: case[key] for key in CASE_COLUMNS}, ensure_ascii=False) + "\n" for case in cases)
