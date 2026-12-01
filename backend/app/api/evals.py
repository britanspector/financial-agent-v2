"""Compliance/admin REST API for M5 evaluations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_policy
from app.db.models import AppUser, EvalCaseResult, EvalRun
from app.db.session import get_session
from app.eval.metrics import compute_metrics
from app.eval.rubric_loader import load_rubrics
from app.eval.runner import dataset_summary, run_evaluation
from app.schemas import (
    EvalAttributionUpdate,
    EvalAttributionUpdateOut,
    EvalCaseResultOut,
    EvalDatasetOut,
    EvalRubricOut,
    EvalRunCreate,
    EvalRunDetailOut,
    EvalRunOut,
)

router = APIRouter(prefix="/api/evals", tags=["evaluations"])
eval_manager = require_policy("manage:eval")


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
    graph = getattr(request.app.state, "agent_graph", None) if payload.mode == "live_qwen" else None
    try:
        run = await run_evaluation(
            session,
            name=payload.name,
            version_tag=payload.version_tag,
            mode=payload.mode,
            domain_filter=payload.domain_filter,
            limit=payload.limit,
            actor_user_id=user.id,
            graph=graph,
            llm=getattr(graph, "llm", None) if graph is not None else None,
        )
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(422, detail=str(exc)) from exc
    return await _detail(session, run)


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
    cases = list((await session.execute(
        select(EvalCaseResult).where(EvalCaseResult.run_id == run.id).order_by(EvalCaseResult.id)
    )).scalars())
    _apply_metrics(run, compute_metrics(cases))
    await session.commit()
    await session.refresh(case)
    await session.refresh(run)
    return EvalAttributionUpdateOut(case=EvalCaseResultOut.model_validate(case), run=EvalRunOut.model_validate(run))
