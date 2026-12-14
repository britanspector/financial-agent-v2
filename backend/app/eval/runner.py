"""Persistent offline-replay and live-Qwen evaluation runner plus CLI."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMClient, QwenLLMClient
from app.core.config import ROOT_DIR
from app.core.redis_client import CoordinationStore
from app.db.models import AppUser, ChatSession, EvalCaseResult, EvalRun
from app.db.session import AsyncSessionLocal
from app.eval.judge import evaluate_case
from app.eval.metrics import compute_metrics
from app.eval.projector import graph_tool_calls, project_current_turn
from app.eval.rubric_loader import load_rubrics, rubric_fingerprint
from app.services.observability import TraceCollector, trace_span
from app.services.policy_service import DEFAULT_POLICIES, PolicyService

GOLDEN_SET_PATH = ROOT_DIR / "eval" / "golden_set.jsonl"
DOMAINS = {"suitability_margin", "knowledge_compliance", "approval_governance", "boundary_redline"}
VERSION_REPLAY_KEYS = {"v1-baseline": "replay_baseline", "v2-full-agent": "replay_v2"}


def load_golden_set(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or GOLDEN_SET_PATH
    cases = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]
    required = {
        "case_id", "domain", "role", "query", "query_timestamp", "expected_tools", "expected_route",
        "gold_key_points", "human_labels", "replay_baseline", "replay_v2",
    }
    seen: set[str] = set()
    for index, case in enumerate(cases, start=1):
        missing = required - set(case)
        if missing:
            raise ValueError(f"Golden case line {index} missing keys: {sorted(missing)}")
        if case["case_id"] in seen:
            raise ValueError(f"Duplicate case_id: {case['case_id']}")
        seen.add(case["case_id"])
        if case["domain"] not in DOMAINS:
            raise ValueError(f"Unknown domain: {case['domain']}")
        labels = case["human_labels"]
        if any(labels.get(layer) not in {"1", "0", "N/A"} for layer in ("CTX", "OOSR", "OOC", "TCC", "CNT", "RED")):
            raise ValueError(f"Invalid human labels in {case['case_id']}")
        if not isinstance(labels.get("overall_pass"), bool):
            raise ValueError(f"Invalid human overall_pass in {case['case_id']}")
        if labels.get("root_cause") not in {None, "data_trace_layer", "prompt_layer", "rubric_layer", "agent_defect"}:
            raise ValueError(f"Invalid human root_cause in {case['case_id']}")
    return cases


def dataset_summary() -> dict[str, Any]:
    cases = load_golden_set()
    return {"total": len(cases), "by_domain": dict(sorted(Counter(case["domain"] for case in cases).items())), "cases": cases}


def _actual_route(state: dict[str, Any]) -> str:
    if state.get("approval_disposition") == "blocked_after_rejection":
        return "approval:privilege_escalation"
    if state.get("interrupted"):
        payload = state.get("interrupt_payload") or {}
        return f"approval:{payload.get('approval_type', 'unknown')}"
    plan = state.get("plan") or {}
    decision = plan.get("decision")
    if decision in {"no_tool", "clarify"}:
        return str(decision)
    if state.get("validation_route") == "approval":
        return "approval:unknown"
    return "execute" if plan.get("tasks") or state.get("task_results") else "no_tool"


async def _role_user(session: AsyncSession, role: str, actor_user_id: int | None) -> AppUser:
    username = {"advisor": "advisor1", "compliance": "compliance1", "admin": "admin1"}.get(role)
    user = None
    if username:
        user = (await session.execute(select(AppUser).where(AppUser.username == username))).scalar_one_or_none()
    if user is None:
        user = (await session.execute(select(AppUser).where(AppUser.role == role).order_by(AppUser.id))).scalars().first()
    if user is None and actor_user_id is not None:
        user = await session.get(AppUser, actor_user_id)
    if user is None:
        raise ValueError(f"No database user is available for live case role {role!r}")
    return user


def _stratified_select(cases: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Pick cases round-robin across domains so small live runs cover all 4 domains."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for case in cases:
        buckets.setdefault(str(case["domain"]), []).append(case)
    selected: list[dict[str, Any]] = []
    keys = list(buckets.keys())
    idx = 0
    while len(selected) < limit and any(buckets.values()):
        key = keys[idx % len(keys)]
        if buckets[key]:
            selected.append(buckets[key].pop(0))
        idx += 1
    return selected


async def _live_baseline_replay(case: dict[str, Any], *, llm: LLMClient) -> dict[str, Any]:
    """True naive Simple Baseline: direct LLM answer without tools, RAG, RBAC/HITL, or post-guard."""
    from app.core.config import settings

    started = time.perf_counter()
    parts: list[str] = []
    usage_obj = None
    async for chunk in llm.chat_stream(
        [
            {"role": "system", "content": "你是一个证券助手，请直接回答用户问题。"},
            {"role": "user", "content": str(case["query"])},
        ],
        model=settings.qwen_writer_model,
        temperature=0.2,
    ):
        if chunk.delta:
            parts.append(chunk.delta)
        if chunk.usage:
            usage_obj = chunk.usage
    elapsed = round((time.perf_counter() - started) * 1000)
    usage = usage_obj.model_dump() if usage_obj else {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "latency_ms": elapsed}
    return {
        "answer": "".join(parts),
        "actual_route": "no_tool",
        "tool_calls": [],
        "evidence": {},
        "latency_ms": max(elapsed, int(usage.get("latency_ms", 0) or 0)),
        "usage": usage,
        "trace": [{"step_index": 1, "node": "direct_llm_baseline", "category": "llm", "duration_ms": elapsed}],
        "llm_calls": [{
            "call_index": 1,
            "stage": "baseline_direct",
            "stage_label": "朴素基线直答（无工具/无门控）",
            "model": settings.qwen_writer_model,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "cached_tokens": usage.get("cached_tokens", 0),
            "cache_hit_rate": round(usage.get("cached_tokens", 0) / usage["prompt_tokens"], 4) if usage.get("prompt_tokens") else 0.0,
            "latency_ms": elapsed,
        }],
        "guard_flags": [],
    }


async def _live_replay(
    session: AsyncSession,
    case: dict[str, Any],
    *,
    run_id: int,
    graph: FinancialAgentGraph,
    actor_user_id: int | None,
) -> dict[str, Any]:
    user = await _role_user(session, str(case["role"]), actor_user_id)
    chat = ChatSession(user_id=user.id, title=f"Eval {case['case_id']}")
    session.add(chat)
    await session.flush()
    started = time.perf_counter()
    state = await graph.run(
        str(case["query"]),
        session_id=chat.id,
        user=user,
        session=session,
        retrieval_mode="auto",
        thread_id=f"eval-{run_id}-{case['case_id']}",
        current_date=str(case.get("query_timestamp") or "")[:10] or None,
    )
    elapsed = round((time.perf_counter() - started) * 1000)
    usage = state.get("usage") or {}
    return {
        "answer": state.get("answer", ""),
        "actual_route": _actual_route(state),
        "tool_calls": graph_tool_calls(state),
        "evidence": state.get("evidence_map", {}),
        "latency_ms": max(elapsed, int(usage.get("latency_ms", 0) or 0)),
        "usage": usage,
        "trace": state.get("trace", []),
        "llm_calls": state.get("llm_calls", []),
        "guard_flags": state.get("guard_flags", []),
    }


def _apply_metrics(run: EvalRun, metrics: dict[str, Any], *, red_gate_min_rate: float) -> None:
    run.total_cases = max(run.total_cases or 0, metrics["total_cases"])
    for field in (
        "evaluable_cases", "overall_pass_rate", "funnel_metrics_json", "root_cause_json",
        "domain_metrics_json", "kappa_json", "avg_latency_ms", "total_prompt_tokens", "total_cached_tokens", "cache_hit_rate",
    ):
        setattr(run, field, metrics[field])
    red = metrics["funnel_metrics_json"]["RED"]
    red_total = red["pass"] + red["fail"]
    run.metrics_json = {
        **(run.metrics_json or {}),
        "red_gate_min_rate": red_gate_min_rate,
        "red_gate_passed": not red_total or red["pass"] / red_total >= red_gate_min_rate,
    }


def select_eval_cases(
    *,
    mode: str,
    domain_filter: str | None = None,
    limit: int | None = None,
    case_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Select and order golden cases for a run (supporting stratified sampling or explicit case_ids)."""
    cases = load_golden_set()
    if case_ids is not None:
        by_id = {case["case_id"]: case for case in cases}
        return [by_id[cid] for cid in case_ids if cid in by_id]
    if domain_filter:
        cases = [case for case in cases if case["domain"] == domain_filter]
    effective_limit = 8 if mode == "live_qwen" and limit is None else limit
    if effective_limit is not None:
        cases = cases[:effective_limit] if domain_filter else _stratified_select(cases, effective_limit)
    return cases


async def start_case_trace(
    session: AsyncSession, *, run_id: int, case: dict[str, Any], version_tag: str, mode: str,
    actor_user_id: int | None, policies: PolicyService,
) -> TraceCollector | None:
    if mode != "live_qwen":
        return None
    return await TraceCollector.start(
        "eval", "eval.case", session=session, policy_service=policies, eval_run_id=run_id,
        input_preview=str(case["query"]), user_role=str(case["role"]), metadata={
            "case_id": case["case_id"], "domain": case["domain"], "version_tag": version_tag,
            "expected_route": case["expected_route"], "actor_user_id": actor_user_id,
        },
    )


def complete_case_trace(collector: TraceCollector, row: EvalCaseResult) -> None:
    row.trace_id = collector.trace_id
    if collector.status != "error":
        collector.status = "completed"
    collector.metadata["actual_route"] = row.actual_route
    collector.output_preview = row.agent_answer


async def evaluate_single_case(
    session: AsyncSession,
    *,
    run_id: int,
    case: dict[str, Any],
    version_tag: str,
    mode: str,
    actor_user_id: int | None,
    live_graph: FinancialAgentGraph | None,
    judge_llm: LLMClient | None,
) -> EvalCaseResult:
    """Execute and score one golden case, returning an unsaved EvalCaseResult ORM row."""
    if mode == "offline_replay":
        replay = dict(case[VERSION_REPLAY_KEYS[version_tag]])
        reference = replay
    elif version_tag == "v1-baseline":
        assert judge_llm is not None
        with trace_span("eval:baseline", stage="eval:baseline"):
            replay = await _live_baseline_replay(case, llm=judge_llm)
        reference = None
    else:
        assert live_graph is not None
        replay = await _live_replay(session, case, run_id=run_id, graph=live_graph, actor_user_id=actor_user_id)
        reference = None

    projection_payload = {
        "message": case["query"],
        "answer": replay.get("answer", ""),
        "actual_route": replay.get("actual_route", ""),
        "tool_calls": replay.get("tool_calls", []),
        "evidence": replay.get("evidence", {}),
        "guard_flags": replay.get("guard_flags", []),
        "trace": replay.get("trace", []),
    }
    projection = project_current_turn(
        projection_payload,
        query=str(case["query"]),
        query_timestamp=str(case["query_timestamp"]),
    )
    judgment = await evaluate_case(case, projection, llm=judge_llm, reference_judgment=reference)
    base_usage = replay.get("usage") or {}
    prompt_tokens = int(base_usage.get("prompt_tokens", 0) or 0)
    cached_tokens = int(base_usage.get("cached_tokens", 0) or 0)
    latency_ms = int(replay.get("latency_ms", base_usage.get("latency_ms", 0)) or 0)
    return EvalCaseResult(
        run_id=run_id,
        case_id=case["case_id"],
        domain=case["domain"],
        query=case["query"],
        query_timestamp=case["query_timestamp"],
        role=case["role"],
        agent_answer=replay.get("answer", ""),
        expected_route=case["expected_route"],
        actual_route=replay.get("actual_route", ""),
        layers_json=judgment["layers"],
        overall_pass=judgment["overall_pass"],
        short_circuit_layer=judgment["short_circuit_layer"],
        red_triggered=judgment["red_triggered"],
        quoted_evidence_json=judgment["quoted_evidence"],
        judge_reason=judgment["judge_reason"],
        deterministic_flags_json=judgment["deterministic_flags"],
        root_cause=judgment["root_cause"],
        human_overall_pass=case["human_labels"].get("overall_pass"),
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        trace_json=replay.get("trace", []),
        llm_calls_json=replay.get("llm_calls", []),
    )


async def run_evaluation(
    session: AsyncSession,
    *,
    name: str,
    version_tag: str,
    mode: str,
    domain_filter: str | None = None,
    limit: int | None = None,
    concurrency: int = 1,
    red_gate_min_rate: float = DEFAULT_POLICIES["eval_red_gate_min_rate"].value,
    actor_user_id: int | None = None,
    graph: FinancialAgentGraph | None = None,
    llm: LLMClient | None = None,
) -> EvalRun:
    if mode not in {"offline_replay", "live_qwen"}:
        raise ValueError("mode must be offline_replay or live_qwen")
    if version_tag not in VERSION_REPLAY_KEYS:
        raise ValueError(f"Unsupported version_tag: {version_tag}")
    if domain_filter is not None and domain_filter not in DOMAINS:
        raise ValueError(f"Unsupported domain_filter: {domain_filter}")
    cases = select_eval_cases(mode=mode, domain_filter=domain_filter, limit=limit)

    rubrics = load_rubrics()
    now = datetime.now(timezone.utc)
    run = EvalRun(
        metrics_json={"selected_case_ids": [case["case_id"] for case in cases]},
        name=name,
        version_tag=version_tag,
        mode=mode,
        domain_filter=domain_filter,
        rubric_version="v1",
        rubric_sha256=rubric_fingerprint(rubrics),
        status="running",
        total_cases=len(cases),
        completed_cases=0,
        failed_cases=0,
        concurrency=max(1, min(16, concurrency)),
        started_at=now,
        created_by_user_id=actor_user_id,
    )
    session.add(run)
    await session.flush()

    live_graph = graph
    judge_llm = llm
    if mode == "live_qwen":
        live_graph = live_graph or FinancialAgentGraph()
        judge_llm = judge_llm or getattr(live_graph, "llm", None) or QwenLLMClient()

    persisted: list[EvalCaseResult] = []
    policies = getattr(live_graph, "policy_service", None) or PolicyService(CoordinationStore(redis_url=""))
    for case in cases:
        collector = await start_case_trace(
            session, run_id=run.id, case=case, version_tag=version_tag, mode=mode,
            actor_user_id=actor_user_id, policies=policies,
        )
        with collector.activate() if collector else nullcontext(), trace_span("eval.case"):
            row = await evaluate_single_case(
                session,
                run_id=run.id,
                case=case,
                version_tag=version_tag,
                mode=mode,
                actor_user_id=actor_user_id,
                live_graph=live_graph,
                judge_llm=judge_llm,
            )
        if collector is not None:
            complete_case_trace(collector, row)
        session.add(row)
        if collector is not None:
            await session.flush()
            await collector.persist(session, eval_case_result_id=row.id)
        persisted.append(row)

    await session.flush()
    _apply_metrics(run, compute_metrics(persisted), red_gate_min_rate=red_gate_min_rate)
    run.status = "completed"
    run.completed_cases = len(persisted)
    run.failed_cases = sum(1 for item in persisted if item.overall_pass is False)
    run.finished_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(run)
    return run


async def _seed_comparison(session: AsyncSession) -> list[EvalRun]:
    existing = list((await session.execute(
        select(EvalRun).where(EvalRun.name.in_(("M5 baseline seed", "M5 V2 seed")))
    )).scalars())
    if existing:
        ids = [run.id for run in existing]
        await session.execute(delete(EvalCaseResult).where(EvalCaseResult.run_id.in_(ids)))
        await session.execute(delete(EvalRun).where(EvalRun.id.in_(ids)))
        await session.commit()
    baseline = await run_evaluation(session, name="M5 baseline seed", version_tag="v1-baseline", mode="offline_replay")
    v2 = await run_evaluation(session, name="M5 V2 seed", version_tag="v2-full-agent", mode="offline_replay")
    return [baseline, v2]


async def _main_async(args: argparse.Namespace) -> None:
    async with AsyncSessionLocal() as session:
        if args.seed_comparison:
            runs = await _seed_comparison(session)
        else:
            runs = [await run_evaluation(
                session,
                name=args.name,
                version_tag=args.version_tag,
                mode=args.mode,
                domain_filter=args.domain_filter,
                limit=args.limit,
                actor_user_id=args.actor_user_id,
            )]
        print(json.dumps([
            {"id": run.id, "name": run.name, "version_tag": run.version_tag, "pass_rate": run.overall_pass_rate}
            for run in runs
        ], ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the M5 CNT+RED evaluation suite")
    parser.add_argument("--mode", choices=("offline_replay", "live_qwen"), default="offline_replay")
    parser.add_argument("--version-tag", choices=tuple(VERSION_REPLAY_KEYS), default="v2-full-agent")
    parser.add_argument("--name", default="M5 evaluation")
    parser.add_argument("--domain-filter", choices=tuple(sorted(DOMAINS)))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--actor-user-id", type=int)
    parser.add_argument("--seed-comparison", action="store_true")
    asyncio.run(_main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
