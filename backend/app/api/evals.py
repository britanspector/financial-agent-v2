"""Compliance/admin REST + SSE API for M5/S2 asynchronous CNT+RED evaluations."""

from __future__ import annotations

from contextlib import aclosing
from collections import Counter
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette.sse import EventSourceResponse

from app.api.deps import require_policy
from app.core.rbac import PolicyDecision
from app.core.redis_client import CoordinationStore
from app.db.models import AppUser, EvalCaseResult, EvalDatasetItem, EvalRun
from app.db.session import AsyncSessionLocal, get_session, session_factory_from
from app.eval.dataset_service import (
    dataset_count, dataset_item_values, draft_dataset_item_from_trace, ensure_golden_seeded, export_dataset_jsonl,
    item_to_case_dict, load_dataset_cases, select_eval_cases_from_db, sync_golden_dataset,
)
from app.eval.golden_dataset import DOMAINS, VERSION_REPLAY_KEYS
from app.eval.metrics import compute_metrics
from app.eval.rubric_loader import load_rubrics, rubric_fingerprint
from app.eval.runner import _apply_metrics, run_evaluation
from app.eval.worker import EvalRunWorker, _run_progress_payload, eval_cancel_key, eval_event_channel
from app.schemas import (
    EvalAttributionUpdate,
    EvalAttributionUpdateOut,
    EvalCaseResultOut,
    EvalDatasetDraftOut,
    EvalDatasetItemCreate,
    EvalDatasetItemOut,
    EvalDatasetItemUpdate,
    EvalDatasetOut,
    EvalDatasetSource,
    EvalDatasetSyncOut,
    EvalRerunFailedCreate,
    EvalRubricOut,
    EvalRunCreate,
    EvalRunDetailOut,
    EvalRunOut,
)

from app.services.sse import with_heartbeats
from app.services.audit import AuditService, record_audit
from app.services.prompt_service import PromptService

SSE_HEARTBEAT_SECONDS = 15.0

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


def _prompt_service(request: Request) -> PromptService:
    return getattr(request.app.state, "prompt_service", None) or PromptService(_coordination(request))


async def _detail(session: AsyncSession, run: EvalRun) -> EvalRunDetailOut:
    cases = list((await session.execute(
        select(EvalCaseResult).where(EvalCaseResult.run_id == run.id).order_by(EvalCaseResult.id)
    )).scalars())
    summary = EvalRunOut.model_validate(run).model_dump()
    return EvalRunDetailOut(**summary, cases=[EvalCaseResultOut.model_validate(case) for case in cases])


@router.get("/rubrics", response_model=list[EvalRubricOut])
async def list_rubrics(user: AppUser = Depends(eval_manager)):
    return [rubric.api_dict() for rubric in load_rubrics()]


@router.get("/dataset", response_model=EvalDatasetOut)
async def get_dataset(
    domain: str | None = None, source: EvalDatasetSource | None = None, search: str | None = None,
    include_inactive: bool = False, user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    matches = await load_dataset_cases(session, active_only=False, domain=domain, source=source, search=search)
    await session.commit()
    active = [case for case in matches if case["is_active"]]
    cases = matches if include_inactive else active
    return EvalDatasetOut(
        total=len(cases), active_total=len(active), cases=cases,
        by_domain=dict(sorted(Counter(case["domain"] for case in cases).items())),
        by_source=dict(Counter(case["source"] for case in cases)),
    )


@router.get("/dataset/draft-from-trace/{trace_id}", response_model=EvalDatasetDraftOut)
async def get_dataset_draft(
    trace_id: str, user: AppUser = Depends(require_policy("view:observability")),
    session: AsyncSession = Depends(get_session),
):
    try:
        return await draft_dataset_item_from_trace(session, trace_id)
    except KeyError as exc:
        raise HTTPException(404, "Trace not found") from exc


async def _find_dataset_item(session: AsyncSession, case_id: str) -> EvalDatasetItem:
    row = await session.scalar(select(EvalDatasetItem).where(EvalDatasetItem.case_id == case_id))
    if row is None:
        raise HTTPException(404, "Evaluation dataset item not found")
    return row


@router.post("/dataset/items", response_model=EvalDatasetItemOut, status_code=201)
async def create_dataset_item(
    payload: EvalDatasetItemCreate, user: AppUser = Depends(eval_manager), session: AsyncSession = Depends(get_session),
):
    await ensure_golden_seeded(session)
    row = EvalDatasetItem(**dataset_item_values(payload.model_dump()), created_by_user_id=user.id)
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "Case ID already exists in the evaluation dataset") from exc
    await record_audit(session, user.id, "create_dataset_item", row.case_id, "allow", {"source": row.source})
    result = item_to_case_dict(row)
    await session.commit()
    return result


@router.patch("/dataset/items/{case_id:path}", response_model=EvalDatasetItemOut)
async def update_dataset_item(
    case_id: str, payload: EvalDatasetItemUpdate, user: AppUser = Depends(eval_manager),
    session: AsyncSession = Depends(get_session),
):
    await ensure_golden_seeded(session)
    row = await _find_dataset_item(session, case_id)
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "At least one dataset field is required")
    for key, value in dataset_item_values(changes).items():
        setattr(row, key, value)
    await session.flush()
    await record_audit(session, user.id, "update_dataset_item", case_id, "allow", {"fields": list(changes)})
    result = item_to_case_dict(row)
    await session.commit()
    return result


@router.delete("/dataset/items/{case_id:path}", status_code=204)
async def delete_dataset_item(case_id: str, user: AppUser = Depends(eval_manager), session: AsyncSession = Depends(get_session)):
    await ensure_golden_seeded(session)
    row = await _find_dataset_item(session, case_id)
    await session.delete(row)
    await record_audit(session, user.id, "delete_dataset_item", case_id, "allow")
    await session.commit()
    return Response(status_code=204)


@router.post("/dataset/sync-golden", response_model=EvalDatasetSyncOut)
async def sync_golden(user: AppUser = Depends(eval_manager), session: AsyncSession = Depends(get_session)):
    imported = await sync_golden_dataset(session)
    total = await dataset_count(session)
    await record_audit(session, user.id, "sync_golden_dataset", "eval_dataset_items", "allow", {"imported": imported, "total": total})
    await session.commit()
    return EvalDatasetSyncOut(imported=imported, total=total)


@router.get("/dataset/export", response_class=PlainTextResponse)
async def export_dataset(
    include_inactive: bool = False, user: AppUser = Depends(eval_manager), session: AsyncSession = Depends(get_session),
):
    content = await export_dataset_jsonl(session, active_only=not include_inactive)
    await session.commit()
    return PlainTextResponse(
        content, media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="eval_dataset.jsonl"'},
    )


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

    policies = request.app.state.policy_service
    prompts = _prompt_service(request)
    concurrency = payload.concurrency
    if concurrency is None:
        concurrency = await policies.get_value(session, "eval_max_concurrency")

    if not use_async:
        red_gate = await policies.get_value(session, "eval_red_gate_min_rate")
        try:
            run = await run_evaluation(
                session,
                name=payload.name,
                version_tag=payload.version_tag,
                mode=payload.mode,
                domain_filter=payload.domain_filter,
                limit=payload.limit,
                concurrency=concurrency,
                red_gate_min_rate=red_gate,
                actor_user_id=user.id,
                graph=graph,
                llm=llm,
                prompt_service=prompts,
            )
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(422, detail=str(exc)) from exc
        return await _detail(session, run)

    cases = await select_eval_cases_from_db(
        session, mode=payload.mode, version_tag=payload.version_tag, domain_filter=payload.domain_filter, limit=payload.limit,
    )
    rubrics = load_rubrics()
    run = EvalRun(
        prompt_versions_json=await prompts.get_active_versions(session),
        name=payload.name,
        version_tag=payload.version_tag,
        mode=payload.mode,
        domain_filter=payload.domain_filter,
        rubric_version="v1",
        rubric_sha256=rubric_fingerprint(rubrics),
        status="queued",
        total_cases=len(cases),
        metrics_json={"selected_case_ids": [case["case_id"] for case in cases]},
        completed_cases=0,
        failed_cases=0,
        concurrency=concurrency,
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
        concurrency=concurrency,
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

    cancelled = await session.execute(
        update(EvalRun)
        .where(EvalRun.id == run_id, EvalRun.status.in_(("queued", "running")))
        .values(status="cancelled", finished_at=datetime.now(timezone.utc))
    )
    if not cancelled.rowcount:
        raise HTTPException(409, detail="Evaluation run is already in a terminal state")
    await session.commit()
    await session.refresh(run)
    _eval_worker(request).request_cancel(run_id)
    coordination = _coordination(request)
    await coordination.set_stream_meta(eval_cancel_key(run_id), {"cancelled": True})
    await coordination.publish_event(eval_event_channel(run_id), _run_progress_payload(run, event="cancelled"))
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
    passed_rows = [row for row in parent_cases if row.overall_pass is True]
    failed_case_ids = [row.case_id for row in parent_cases if row.overall_pass is not True]
    persisted_case_ids = {row.case_id for row in parent_cases}
    selected_case_ids = (parent.metrics_json or {}).get("selected_case_ids", [])
    missing_case_ids = [case_id for case_id in selected_case_ids if case_id not in persisted_case_ids]
    retry_case_ids = list(dict.fromkeys(failed_case_ids + missing_case_ids))
    if not retry_case_ids:
        raise HTTPException(409, detail="Parent run has zero failed or unstarted cases to rerun")

    parent_mode = "live_qwen" if parent.mode == "live" else parent.mode
    cases_to_run = await select_eval_cases_from_db(
        session, mode=parent_mode, version_tag=parent.version_tag, case_ids=retry_case_ids,
    )
    if not cases_to_run:
        raise HTTPException(409, detail="The cases to rerun are no longer in the evaluation dataset")
    rubrics = load_rubrics()
    child_name = (payload.name or f"{parent.name} · 失败补跑 ({len(cases_to_run)} 条)")[:200]
    use_async = payload.async_execution if payload.async_execution is not None else (parent_mode == "live_qwen")

    child = EvalRun(
        prompt_versions_json=await _prompt_service(request).get_active_versions(session),
        name=child_name,
        version_tag=parent.version_tag,
        mode=parent_mode,
        domain_filter=parent.domain_filter,
        rubric_version="v1",
        rubric_sha256=rubric_fingerprint(rubrics),
        status="queued",
        total_cases=len(passed_rows) + len(cases_to_run),
        metrics_json={
            "selected_case_ids": [row.case_id for row in passed_rows] + [case["case_id"] for case in cases_to_run],
        },
        completed_cases=len(passed_rows),
        failed_cases=0,
        concurrency=payload.concurrency,
        parent_run_id=parent.id,
        created_by_user_id=user.id,
    )
    session.add(child)
    await session.flush()

    # Copy already-passed cases free of charge (0 LLM calls, 0 extra tokens).
    copied_rows: list[EvalCaseResult] = []
    for src in passed_rows:
        clone = EvalCaseResult(
            run_id=child.id,
            trace_id=src.trace_id,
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
    red_gate = await request.app.state.policy_service.get_value(session, "eval_red_gate_min_rate")
    _apply_metrics(child, compute_metrics(copied_rows), red_gate_min_rate=red_gate)
    child.completed_cases = len(passed_rows)
    await session.commit()
    await session.refresh(child)

    graph = getattr(request.app.state, "agent_graph", None) if parent_mode == "live_qwen" else None
    llm = getattr(graph, "llm", None) if graph is not None else None
    worker = _eval_worker(request)

    if use_async:
        worker.enqueue(
            child.id,
            cases_to_run,
            version_tag=parent.version_tag,
            mode=parent_mode,
            concurrency=payload.concurrency,
            actor_user_id=user.id,
            session_factory=_session_factory(request),
            coordination=_coordination(request),
            graph=graph,
            llm=llm,
        )
        return await _detail(session, child)

    child_id = child.id
    version_tag, mode, actor_user_id = parent.version_tag, parent_mode, user.id
    await session.close()
    await worker.execute_run(
        child_id,
        cases_to_run,
        version_tag=version_tag,
        mode=mode,
        concurrency=payload.concurrency,
        actor_user_id=actor_user_id,
        session_factory=_session_factory(request),
        coordination=_coordination(request),
        graph=graph,
        llm=llm,
    )
    session.expire_all()
    refreshed = await session.get(EvalRun, child_id)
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

    session_factory = session_factory_from(session)
    await session.close()
    coordination = _coordination(request)
    channel = eval_event_channel(run_id)

    async def snapshot():
        async with session_factory() as snapshot_session:
            row = await snapshot_session.get(EvalRun, run_id)
            return _run_progress_payload(row, event="snapshot") if row is not None else None

    async def event_generator():
        async with coordination.subscribe_events(channel) as stream:
            initial = await snapshot()
            if initial is None:
                return
            yield {"event": "progress", "data": json.dumps(initial, ensure_ascii=False)}
            terminal = {"completed", "failed", "cancelled"}
            if initial["status"] in terminal:
                return
            async with aclosing(with_heartbeats(stream, SSE_HEARTBEAT_SECONDS)) as events:
                async for payload in events:
                    if await request.is_disconnected():
                        return
                    if payload is None:
                        payload = await snapshot()
                        if payload is None:
                            return
                        if payload["status"] not in terminal:
                            yield {"event": "ping", "data": json.dumps({"run_id": run_id})}
                            continue
                    yield {"event": "progress", "data": json.dumps(payload, ensure_ascii=False)}
                    if payload.get("status") in terminal:
                        return

    return EventSourceResponse(event_generator())


@router.patch("/cases/{case_result_id}/attribution", response_model=EvalAttributionUpdateOut)
async def update_attribution(
    case_result_id: int,
    payload: EvalAttributionUpdate,
    request: Request,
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
    red_gate = await request.app.state.policy_service.get_value(session, "eval_red_gate_min_rate")
    _apply_metrics(run, compute_metrics(all_cases), red_gate_min_rate=red_gate)
    await AuditService.record(
        session, user.id, "eval_attribution_updated", f"eval_case_result:{case.id}",
        PolicyDecision.ALLOW.value, {"run_id": run.id, **payload.model_dump(exclude_unset=True)},
    )
    await session.commit()
    await session.refresh(case)
    await session.refresh(run)
    return EvalAttributionUpdateOut(case=EvalCaseResultOut.model_validate(case), run=EvalRunOut.model_validate(run))
