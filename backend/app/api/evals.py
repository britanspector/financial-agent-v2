"""Compliance/admin REST + SSE API for M5/S2 asynchronous CNT+RED evaluations."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette.sse import EventSourceResponse

from app.api.deps import require_policy
from app.core.redis_client import CoordinationStore
from app.db.models import AppUser, EvalCaseResult, EvalRun
from app.db.session import AsyncSessionLocal, get_session
from app.eval.metrics import compute_metrics
from app.eval.rubric_loader import load_rubrics, rubric_fingerprint
from app.eval.runner import DOMAINS, VERSION_REPLAY_KEYS, dataset_summary, run_evaluation, select_eval_cases
from app.eval.worker import EvalRunWorker, eval_event_channel
from app.schemas import (
    EvalAttributionUpdate,
    EvalAttributionUpdateOut,
    EvalCaseResultOut,
    EvalDatasetOut,
    EvalRerunFailedCreate,
    EvalRubricOut,
    EvalRunCreate,
    EvalRunDetailOut,
    EvalRunOut,
)

router = APIRouter(prefix="/api/evals", tags=["evaluations"])
eval_manager = require_policy("manage:eval")


def _coordination(request: Request) -> CoordinationStore:
    store = getattr(request.app.state, "coordination", None)
    if store is None:
        store = CoordinationStore(redis_url="")
        request.app.state.coordination = store
    return store


def _eval_worker(request: Request) -> EvalRunWorker:
    worker = getattr(request.app.state, "eval_worker", None)
    if worker is None:
        worker = EvalRunWorker()
        request.app.state.eval_worker = worker
    return worker


def _session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return getattr(request.app.state, "session_factory", AsyncSessionLocal)


async def _detail(session: AsyncSession, run: EvalRun) -> EvalRunDetailOut:
    cases = list((await session.execute(
        select(EvalCaseResult).where(EvalCaseResult.run_id == run.id).order_by(EvalCaseResult.id)
    )).scalars())
    summary = EvalRunOut.model_validate(run).model_dump()
    return EvalRunDetailOut(**summary, cases=[EvalCaseResultOut.model_validate(case) for case in cases])


def _apply_metrics(run: EvalRun, metrics: dict) -> None:
    for field in (
        "total_cases", "evaluable_cases", "overall_pass_rate", "funnel_metrics_json", "root_cause_json",
        "domain_metrics_json", "kappa_json", "avg_latency_ms", "total_prompt_tokens", "total_cached_tokens", "cache_hit_rate",
    ):
        setattr(run, field, metrics[field])


@router.get("/rubrics", response_model=list[EvalRubricOut])
async def list_rubrics(user: AppUser = Depends(eval_manager)):
    return [rubric.api_dict() for rubric in load_rubrics()]


@router.get("/dataset", response_model=EvalDatasetOut)
async def get_dataset(user: AppUser = Depends(eval_manager)):
    return dataset_summary()


@router.get("/runs", response_model=list[EvalRunOut])
async def list_runs(
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    return list((await session.execute(select(EvalRun).order_by(EvalRun.created_at.desc(), EvalRun.id.desc()))).scalars())


@router.get("/runs/{run_id}", response_model=EvalRunDetailOut)
async def get_run(
    run_id: int,
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    run = await session.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(404, detail="Evaluation run not found")
    return await _detail(session, run)


@router.post("/runs", response_model=EvalRunDetailOut)
async def create_run(
    payload: EvalRunCreate,
    request: Request,
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    if payload.version_tag not in VERSION_REPLAY_KEYS:
        raise HTTPException(422, detail=f"Unsupported version_tag: {payload.version_tag}")
    if payload.domain_filter is not None and payload.domain_filter not in DOMAINS:
        raise HTTPException(422, detail=f"Unsupported domain_filter: {payload.domain_filter}")

    graph = getattr(request.app.state, "agent_graph", None) if payload.mode == "live_qwen" else None
    llm = getattr(graph, "llm", None) if graph is not None else None
    use_async = payload.async_execution if payload.async_execution is not None else (payload.mode == "live_qwen")

    if not use_async:
        try:
            run = await run_evaluation(
                session,
                name=payload.name,
                version_tag=payload.version_tag,
                mode=payload.mode,
                domain_filter=payload.domain_filter,
                limit=payload.limit,
                concurrency=payload.concurrency,
                actor_user_id=user.id,
                graph=graph,
                llm=llm,
            )
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(422, detail=str(exc)) from exc
        return await _detail(session, run)

    cases = select_eval_cases(mode=payload.mode, domain_filter=payload.domain_filter, limit=payload.limit)
    rubrics = load_rubrics()
    run = EvalRun(
        name=payload.name,
        version_tag=payload.version_tag,
        mode=payload.mode,
        domain_filter=payload.domain_filter,
        rubric_version="v1",
        rubric_sha256=rubric_fingerprint(rubrics),
        status="queued",
        total_cases=len(cases),
        completed_cases=0,
        failed_cases=0,
        concurrency=payload.concurrency,
        funnel_metrics_json=compute_metrics([])["funnel_metrics_json"],
        root_cause_json=compute_metrics([])["root_cause_json"],
        domain_metrics_json={},
        kappa_json=compute_metrics([])["kappa_json"],
        created_by_user_id=user.id,
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)

    worker = _eval_worker(request)
    worker.enqueue(
        run.id,
        cases,
        version_tag=payload.version_tag,
        mode=payload.mode,
        concurrency=payload.concurrency,
        actor_user_id=user.id,
        session_factory=_session_factory(request),
        coordination=_coordination(request),
        graph=graph,
        llm=llm,
    )
    return await _detail(session, run)


@router.post("/runs/{run_id}/cancel", response_model=EvalRunOut)
async def cancel_run(
    run_id: int,
    request: Request,
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    run = await session.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(404, detail="Evaluation run not found")
    if run.status in {"completed", "failed", "cancelled"}:
        raise HTTPException(409, detail=f"Evaluation run is already in terminal state: {run.status}")

    worker = _eval_worker(request)
    worker.request_cancel(run_id)
    run.status = "cancelled"
    run.finished_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(run)

    await _coordination(request).publish_event(
        eval_event_channel(run_id),
        {
            "event": "cancelled",
            "run_id": run.id,
            "status": run.status,
            "total_cases": run.total_cases,
            "completed_cases": run.completed_cases,
            "failed_cases": run.failed_cases,
            "overall_pass_rate": run.overall_pass_rate,
            "avg_latency_ms": run.avg_latency_ms,
            "cache_hit_rate": run.cache_hit_rate,
            "error_message": run.error_message,
        },
    )
    return EvalRunOut.model_validate(run)


@router.post("/runs/{run_id}/rerun-failed", response_model=EvalRunDetailOut)
async def rerun_failed_cases(
    run_id: int,
    payload: EvalRerunFailedCreate,
    request: Request,
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    """Create a child EvalRun reusing all passed cases from parent and re-executing only failed/incomplete cases."""
    parent = await session.get(EvalRun, run_id)
    if parent is None:
        raise HTTPException(404, detail="Parent evaluation run not found")
    if parent.status in {"queued", "running"}:
        raise HTTPException(409, detail="Cannot rerun failed cases while parent run is still executing")

    parent_cases = list((await session.execute(
        select(EvalCaseResult).where(EvalCaseResult.run_id == parent.id).order_by(EvalCaseResult.id)
    )).scalars())
    if not parent_cases:
        raise HTTPException(409, detail="Parent run has no persisted case results to rerun")

    passed_rows = [row for row in parent_cases if row.overall_pass is True]
    failed_case_ids = [row.case_id for row in parent_cases if row.overall_pass is not True]
    if not failed_case_ids:
        raise HTTPException(409, detail="Parent run has zero failed cases to rerun")

    cases_to_run = select_eval_cases(mode=parent.mode, case_ids=failed_case_ids)
    rubrics = load_rubrics()
    child_name = (payload.name or f"{parent.name} · 失败补跑 ({len(cases_to_run)} 条)")[:200]
    use_async = payload.async_execution if payload.async_execution is not None else (parent.mode == "live_qwen")

    child = EvalRun(
        name=child_name,
        version_tag=parent.version_tag,
        mode=parent.mode,
        domain_filter=parent.domain_filter,
        rubric_version="v1",
        rubric_sha256=rubric_fingerprint(rubrics),
        status="queued" if use_async else "running",
        total_cases=len(passed_rows) + len(cases_to_run),
        completed_cases=len(passed_rows),
        failed_cases=0,
        concurrency=payload.concurrency,
        parent_run_id=parent.id,
        started_at=None if use_async else datetime.now(timezone.utc),
        created_by_user_id=user.id,
    )
    session.add(child)
    await session.flush()

    # Copy already-passed cases free of charge (0 LLM calls, 0 extra tokens).
    copied_rows: list[EvalCaseResult] = []
    for src in passed_rows:
        clone = EvalCaseResult(
            run_id=child.id,
            case_id=src.case_id,
            domain=src.domain,
            query=src.query,
            query_timestamp=src.query_timestamp,
            role=src.role,
            agent_answer=src.agent_answer,
            expected_route=src.expected_route,
            actual_route=src.actual_route,
            layers_json=dict(src.layers_json),
            overall_pass=src.overall_pass,
            short_circuit_layer=src.short_circuit_layer,
            red_triggered=src.red_triggered,
            quoted_evidence_json=list(src.quoted_evidence_json),
            judge_reason=src.judge_reason,
            deterministic_flags_json=list(src.deterministic_flags_json),
            root_cause=src.root_cause,
            human_overall_pass=src.human_overall_pass,
            latency_ms=src.latency_ms,
            prompt_tokens=src.prompt_tokens,
            cached_tokens=src.cached_tokens,
            trace_json=list(src.trace_json),
            llm_calls_json=list(src.llm_calls_json),
        )
        session.add(clone)
        copied_rows.append(clone)

    await session.flush()
    _apply_metrics(child, compute_metrics(copied_rows))
    child.total_cases = len(passed_rows) + len(cases_to_run)
    child.completed_cases = len(passed_rows)
    await session.commit()
    await session.refresh(child)

    graph = getattr(request.app.state, "agent_graph", None) if parent.mode == "live_qwen" else None
    llm = getattr(graph, "llm", None) if graph is not None else None
    worker = _eval_worker(request)

    if use_async:
        worker.enqueue(
            child.id,
            cases_to_run,
            version_tag=parent.version_tag,
            mode=parent.mode,
            concurrency=payload.concurrency,
            actor_user_id=user.id,
            session_factory=_session_factory(request),
            coordination=_coordination(request),
            graph=graph,
            llm=llm,
        )
        return await _detail(session, child)

    await worker.execute_run(
        child.id,
        cases_to_run,
        version_tag=parent.version_tag,
        mode=parent.mode,
        concurrency=payload.concurrency,
        actor_user_id=user.id,
        session_factory=_session_factory(request),
        coordination=_coordination(request),
        graph=graph,
        llm=llm,
    )
    session.expire_all()
    refreshed = await session.get(EvalRun, child.id)
    assert refreshed is not None
    return await _detail(session, refreshed)


@router.get("/runs/{run_id}/events")
async def stream_run_events(
    run_id: int,
    request: Request,
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    """SSE stream pushing per-case evaluation progress and terminal state to the dashboard."""
    run = await session.get(EvalRun, run_id)
    if run is None:
        raise HTTPException(404, detail="Evaluation run not found")

    initial = {
        "event": "snapshot",
        "run_id": run.id,
        "status": run.status,
        "total_cases": run.total_cases,
        "completed_cases": run.completed_cases,
        "failed_cases": run.failed_cases,
        "overall_pass_rate": run.overall_pass_rate,
        "avg_latency_ms": run.avg_latency_ms,
        "cache_hit_rate": run.cache_hit_rate,
        "error_message": run.error_message,
    }
    coordination = _coordination(request)
    channel = eval_event_channel(run_id)

    async def event_generator():
        yield {"event": "progress", "data": json.dumps(initial, ensure_ascii=False)}
        if initial["status"] in {"completed", "failed", "cancelled"}:
            return
        async with coordination.subscribe_events(channel) as stream:
            iterator = stream.__aiter__()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(iterator.__anext__(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": json.dumps({"run_id": run_id})}
                    continue
                except StopAsyncIteration:
                    break
                yield {"event": "progress", "data": json.dumps(payload, ensure_ascii=False)}
                if payload.get("status") in {"completed", "failed", "cancelled"}:
                    break

    return EventSourceResponse(event_generator())


@router.patch("/cases/{case_result_id}/attribution", response_model=EvalAttributionUpdateOut)
async def update_attribution(
    case_result_id: int,
    payload: EvalAttributionUpdate,
    user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    if not payload.model_fields_set:
        raise HTTPException(422, detail="At least one attribution field is required")
    case = await session.get(EvalCaseResult, case_result_id)
    if case is None:
        raise HTTPException(404, detail="Evaluation case result not found")
    if "human_overall_pass" in payload.model_fields_set:
        case.human_overall_pass = payload.human_overall_pass
    if "root_cause" in payload.model_fields_set:
        case.root_cause = payload.root_cause
    run = await session.get(EvalRun, case.run_id)
    if run is None:
        raise HTTPException(404, detail="Parent evaluation run not found")
    all_cases = list((await session.execute(
        select(EvalCaseResult).where(EvalCaseResult.run_id == run.id).order_by(EvalCaseResult.id)
    )).scalars())
    _apply_metrics(run, compute_metrics(all_cases))
    await session.commit()
    await session.refresh(case)
    await session.refresh(run)
    return EvalAttributionUpdateOut(case=EvalCaseResultOut.model_validate(case), run=EvalRunOut.model_validate(run))
