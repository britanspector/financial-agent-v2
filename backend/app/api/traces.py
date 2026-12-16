"""Admin-only search, inspection, and retention for local agent traces."""

from collections import Counter
from datetime import datetime, time, timedelta, timezone
import json
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.llm import LLMUsage
from app.api.deps import require_policy
from app.core.config import settings
from app.db.models import AgentObservation, AgentTrace, AppUser, TraceScore
from app.db.session import get_session
from app.schemas import (
    AgentTraceDetailOut, AgentTraceOut, FeedbackRating, PlaygroundModelsOut, PlaygroundRunOut, PlaygroundRunRequest,
    TraceCleanupResponse, TraceListResponse, TraceScoreCreate, TraceScoreOut, TraceSummaryOut,
)
from app.services.audit import record_audit
from app.services.observability import cleanup_expired_traces
from app.services.online_eval_service import ONLINE_RED_ALERT, ONLINE_RED_CHECK
from app.services.prompt_service import PROMPT_NAME_PATTERN

observability_admin = require_policy("view:observability")
router = APIRouter(prefix="/api/traces", tags=["traces"], dependencies=[Depends(observability_admin)])


def _window_start(days: int) -> datetime:
    day = datetime.now(timezone.utc).date() - timedelta(days=max(1, min(days, 90)) - 1)
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def _ratio(part: int | float, total: int) -> float:
    return part / total if total else 0.0


def _percentile(sorted_values: list[int], quantile: float) -> float:
    if not sorted_values:
        return 0
    position = (len(sorted_values) - 1) * quantile
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    return round(sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower), 2)


@router.get("/summary", response_model=TraceSummaryOut)
async def trace_summary(days: int = 7, session: AsyncSession = Depends(get_session)):
    start = _window_start(days)
    rows = await session.stream(select(
        AgentTrace.source, AgentTrace.status, AgentTrace.fallback_count, AgentTrace.total_latency_ms,
        AgentTrace.prompt_tokens, AgentTrace.completion_tokens, AgentTrace.cached_tokens,
        AgentTrace.created_at, AgentTrace.models_used_json,
    ).where(AgentTrace.created_at >= start))
    by_source: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    by_model: Counter[str] = Counter()
    daily = {
        (start.date() + timedelta(days=offset)).isoformat(): Counter()
        for offset in range(max(1, min(days, 90)))
    }
    latencies: list[int] = []
    fallbacks = prompt = completion = cached = 0
    async for row in rows:
        by_source[row.source] += 1
        by_status[row.status] += 1
        by_model.update(set(row.models_used_json))
        fallbacks += row.fallback_count > 0
        latencies.append(row.total_latency_ms)
        prompt += row.prompt_tokens
        completion += row.completion_tokens
        cached += row.cached_tokens
        created = row.created_at
        day = (created.astimezone(timezone.utc) if created.tzinfo else created).date().isoformat()
        point = daily.get(day)
        if point is not None:
            point["count"] += 1
            point["errors"] += row.status == "error"
            point["latency"] += row.total_latency_ms
            point["prompt"] += row.prompt_tokens
    count = len(latencies)
    errors = by_status.get("error", 0)
    latencies.sort()
    user_feedback = (TraceScore.name == "user_feedback") & (TraceScore.source == "user")
    red_check = (TraceScore.name == ONLINE_RED_CHECK) & (TraceScore.source == "online_eval")
    score_counts = (await session.execute(select(
        func.count().filter(user_feedback, TraceScore.string_value == "thumbs_up").label("feedback_up_count"),
        func.count().filter(user_feedback, TraceScore.string_value == "thumbs_down").label("feedback_down_count"),
        func.count().filter(red_check).label("online_red_checked_count"),
        func.count().filter(red_check, TraceScore.string_value == "RED_FAIL").label("online_red_fail_count"),
    ).where(TraceScore.created_at >= start))).one()
    return TraceSummaryOut(
        **score_counts._mapping,
        total_traces=count, error_traces=errors, error_rate=_ratio(errors, count),
        fallback_traces=fallbacks, fallback_rate=_ratio(fallbacks, count),
        avg_latency_ms=_ratio(sum(latencies), count),
        p50_latency_ms=_percentile(latencies, 0.50), p95_latency_ms=_percentile(latencies, 0.95),
        total_prompt_tokens=prompt, total_completion_tokens=completion, total_cached_tokens=cached,
        cache_hit_rate=_ratio(cached, prompt), by_source=dict(by_source), by_status=dict(by_status),
        by_model=dict(by_model), daily_series=[
            {"date": date, "count": point["count"], "error_count": point["errors"],
             "avg_latency_ms": _ratio(point["latency"], point["count"]), "prompt_tokens": point["prompt"]}
            for date, point in daily.items()
        ],
    )


@router.get("", response_model=TraceListResponse)
async def list_traces(
    source: str | None = None, status: str | None = None, user_role: str | None = None,
    model: str | None = None, has_fallback: bool | None = None, has_error: bool | None = None,
    has_guard_flags: bool | None = None, search: str | None = Query(None, max_length=500),
    has_red_alert: bool | None = None, feedback: FeedbackRating | None = None,
    prompt_version: str | None = Query(None, max_length=111),
    min_latency_ms: int | None = Query(None, ge=0), days: int = 7,
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
):
    filters = [AgentTrace.created_at >= _window_start(days)]
    postgres = session.get_bind().dialect.name == "postgresql"
    for column, value in ((AgentTrace.source, source), (AgentTrace.status, status), (AgentTrace.user_role, user_role)):
        if value is not None:
            filters.append(column == value)
    for condition, flag in (
        (AgentTrace.fallback_count > 0, has_fallback),
        (AgentTrace.status == "error", has_error),
        (AgentTrace.guard_flag_count > 0, has_guard_flags),
    ):
        if flag is not None:
            filters.append(condition if flag else ~condition)
    if model is not None:
        filters.append(_contains_json_item(AgentTrace.models_used_json, model, postgres=postgres))
    if has_red_alert is not None:
        alert = _contains_json_item(AgentTrace.tags_json, ONLINE_RED_ALERT, postgres=postgres)
        filters.append(alert if has_red_alert else ~alert)
    if feedback is not None:
        filters.append(select(1).where(
            TraceScore.trace_id == AgentTrace.trace_id, TraceScore.name == "user_feedback",
            TraceScore.source == "user", TraceScore.string_value == feedback,
        ).exists())
    if prompt_version is not None:
        match = re.fullmatch(f"({PROMPT_NAME_PATTERN}):([1-9][0-9]{{0,9}})", prompt_version)
        if match is None or int(match[2]) > 2_147_483_647:
            raise HTTPException(422, "prompt_version must be in name:version format")
        name, version = match[1], int(match[2])
        filters.append(
            cast(AgentTrace.prompt_versions_json, JSONB).contains({name: version}) if postgres
            else AgentTrace.prompt_versions_json[name].as_integer() == version,
        )
    if search and search.strip():
        filters.append(or_(*(column.icontains(search.strip(), autoescape=True) for column in (
            AgentTrace.trace_id, AgentTrace.name, AgentTrace.username, AgentTrace.thread_id,
            AgentTrace.input_preview, AgentTrace.output_preview, AgentTrace.error_message,
        ))))
    if min_latency_ms is not None:
        filters.append(AgentTrace.total_latency_ms >= min_latency_ms)
    total = await session.scalar(select(func.count()).select_from(AgentTrace).where(*filters))
    items = (await session.scalars(select(AgentTrace).where(*filters)
        .order_by(AgentTrace.created_at.desc(), AgentTrace.id.desc()).offset(offset).limit(limit))).all()
    return TraceListResponse(total=total or 0, items=[AgentTraceOut.model_validate(item) for item in items])


def _contains_json_item(column, value: str, *, postgres: bool):
    if postgres:
        return cast(column, JSONB).contains([value])
    items = func.json_each(column).table_valued("value")
    return select(1).select_from(items).where(items.c.value == value).exists()


@router.get("/playground/models", response_model=PlaygroundModelsOut)
async def playground_models(session: AsyncSession = Depends(get_session)):
    configured = [
        settings.qwen_planner_model, settings.qwen_writer_model, settings.qwen_fast_model,
        settings.eval_judge_model, *settings.fallback_model_list,
    ]
    observed: set[str] = set()
    async for models in await session.stream_scalars(select(AgentTrace.models_used_json)):
        observed.update(model for model in models if isinstance(model, str) and model)
    return PlaygroundModelsOut(
        default_model=settings.qwen_planner_model,
        models=list(dict.fromkeys(model for model in [*configured, *sorted(observed)] if model)),
    )


async def _run_generation(llm, payload: PlaygroundRunRequest):
    messages = [message.model_dump() for message in payload.messages]
    json_mode = payload.response_format_mode == "json_object"
    if callable(complete := getattr(llm, "chat_complete", None)):
        return await complete(
            messages, model=payload.model, temperature=payload.temperature,
            response_format={"type": "json_object"} if json_mode else None, allow_fallback=payload.allow_fallback,
        )
    if json_mode:
        parsed, usage = await llm.chat_json(messages, model=payload.model, temperature=payload.temperature)
        return json.dumps(parsed, ensure_ascii=False), parsed, None, payload.model, usage
    parts: list[str] = []
    usage = LLMUsage()
    async for chunk in llm.chat_stream(messages, model=payload.model, temperature=payload.temperature):
        parts.append(chunk.delta)
        if chunk.usage is not None:
            usage = chunk.usage
    return "".join(parts), None, None, payload.model, usage


@router.post("/playground/run", response_model=PlaygroundRunOut)
async def playground_run(
    payload: PlaygroundRunRequest, request: Request, user: AppUser = Depends(observability_admin),
    session: AsyncSession = Depends(get_session),
):
    try:
        raw, parsed, parse_error, model, usage = await _run_generation(request.app.state.agent_graph.llm, payload)
    except RuntimeError as exc:
        if "QWEN_API_KEY" in str(exc):
            raise HTTPException(400, "QWEN_API_KEY is required to run the Playground") from exc
        raise
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"LLM provider returned HTTP {exc.response.status_code}") from exc
    except (httpx.HTTPError, TimeoutError, ConnectionError) as exc:
        raise HTTPException(502, "Could not complete the request to the LLM provider") from exc
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(502, "The LLM provider returned an invalid response") from exc

    await record_audit(
        session, user.id, "playground_replay", payload.source_observation_id or payload.source_trace_id or "playground",
        "allow", {
            "model_requested": payload.model, "model_used": model, "response_format_mode": payload.response_format_mode,
            "prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens,
            "latency_ms": usage.latency_ms,
        },
    )
    await session.commit()
    return PlaygroundRunOut(
        model_requested=payload.model, model_used=model, raw_output=raw, parsed_json=parsed, parse_error=parse_error,
        prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens, cached_tokens=usage.cached_tokens,
        cache_hit_rate=round(_ratio(usage.cached_tokens, usage.prompt_tokens), 4), latency_ms=usage.latency_ms,
        executed_at=datetime.now(timezone.utc),
    )


@router.get("/{trace_id}", response_model=AgentTraceDetailOut)
async def trace_detail(trace_id: str, session: AsyncSession = Depends(get_session)):
    row = await _get_trace(session, trace_id)
    observations = (await session.scalars(select(AgentObservation)
        .where(AgentObservation.trace_id == trace_id)
        .order_by(AgentObservation.sequence, AgentObservation.id))).all()
    scores = (await session.scalars(select(TraceScore).where(TraceScore.trace_id == trace_id)
        .order_by(TraceScore.created_at.desc(), TraceScore.id.desc()))).all()
    return AgentTraceDetailOut(**AgentTraceOut.model_validate(row).model_dump(), observations=observations, scores=scores)


async def _get_trace(session: AsyncSession, trace_id: str) -> AgentTrace:
    trace = await session.scalar(select(AgentTrace).where(AgentTrace.trace_id == trace_id))
    if trace is None:
        raise HTTPException(404, "Trace not found")
    return trace


@router.post("/{trace_id}/scores", response_model=TraceScoreOut)
async def create_trace_score(
    trace_id: str, payload: TraceScoreCreate, user: AppUser = Depends(observability_admin),
    session: AsyncSession = Depends(get_session),
):
    trace = await _get_trace(session, trace_id)
    if payload.observation_id is not None and await session.scalar(select(AgentObservation.id).where(
        AgentObservation.trace_id == trace_id, AgentObservation.observation_id == payload.observation_id,
    )) is None:
        raise HTTPException(404, "Observation not found on trace")
    row = TraceScore(
        **payload.model_dump(), trace_id=trace_id, message_id=trace.message_id, source="admin",
        created_by_user_id=user.id, created_by_username=user.username,
    )
    session.add(row)
    await record_audit(session, user.id, "create_trace_score", f"trace:{trace_id}", "allow", {
        "name": payload.name, "observation_id": payload.observation_id,
    })
    await session.commit()
    return row


@router.post("/{trace_id}/online-red-check", response_model=TraceScoreOut)
async def online_red_check(
    trace_id: str, request: Request, user: AppUser = Depends(observability_admin),
    session: AsyncSession = Depends(get_session),
):
    try:
        return await request.app.state.online_eval_service.evaluate_trace_red(
            session, trace_id=trace_id, actor=user, llm=getattr(request.app.state.agent_graph, "llm", None),
        )
    except KeyError as exc:
        raise HTTPException(404, "Trace not found") from exc


@router.post("/cleanup", response_model=TraceCleanupResponse)
async def cleanup(
    request: Request, days: int | None = None, user: AppUser = Depends(observability_admin),
    session: AsyncSession = Depends(get_session),
):
    if days is None:
        days = await request.app.state.policy_service.get_value(session, "trace_retention_days", 30)
    days = max(1, min(days, 365))
    traces, observations = await cleanup_expired_traces(session, days)
    result = TraceCleanupResponse(deleted_traces=traces, deleted_observations=observations, retention_days=days)
    await record_audit(session, user.id, "cleanup_traces", "agent_traces", "allow", result.model_dump())
    await session.commit()
    return result
