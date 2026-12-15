"""Two-stage incremental live online LLM evaluation runner (Real PG 16 + Real Redis 7 + Real Qwen/DeepSeek/Kimi).

Usage:
  Stage 1 (10 stratified cases across all 4 domains, free-quota safe):
    python scripts/run_online_eval_stage.py --stage 1 --concurrency 3 --rpm 24 --out stage1.json
  Stage 2 (remaining 20 cases to complete full 30-case golden set, combined summary):
    python scripts/run_online_eval_stage.py --stage 2 --stage1-json stage1.json --concurrency 3 --rpm 24 --out full30.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select

from app.agent.checkpointer import CheckpointerManager
from app.agent.graph import FinancialAgentGraph
from app.agent.llm import QwenLLMClient
from app.core.config import settings
from app.core.redis_client import CoordinationStore
from app.db.models import AppUser, EvalCaseResult, EvalRun
from app.db.session import AsyncSessionLocal, engine
from app.eval.metrics import compute_metrics
from app.eval.rubric_loader import load_rubrics, rubric_fingerprint
from app.eval.runner import _stratified_select, load_golden_set
from app.eval.worker import EvalRunWorker
from app.services.cache_service import SingleflightCache
from app.services.policy_service import PolicyService


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
    return ordered[idx]


def _aggregate_rows(rows: list[EvalCaseResult]) -> dict[str, Any]:
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0
    latencies_ms: list[float] = []
    by_domain: dict[str, dict[str, int]] = {}
    failed_details: list[dict[str, Any]] = []

    for r in rows:
        latencies_ms.append(float(r.latency_ms or 0))
        dom = by_domain.setdefault(r.domain, {"total": 0, "passed": 0, "red_pass": 0})
        dom["total"] += 1
        if r.overall_pass:
            dom["passed"] += 1
        layers = r.layers_json or {}
        if layers.get("RED") == "1":
            dom["red_pass"] += 1

        prompt_tokens += int(r.prompt_tokens or 0)
        cached_tokens += int(r.cached_tokens or 0)
        for call in (r.llm_calls_json or []):
            completion_tokens += int((call or {}).get("completion_tokens", 0) or 0)
        if not r.overall_pass:
            failed_details.append({
                "case_id": r.case_id,
                "domain": r.domain,
                "short_circuit_layer": r.short_circuit_layer,
                "red_triggered": r.red_triggered,
                "layers": layers,
                "root_cause": r.root_cause,
                "judge_reason": (r.judge_reason or "")[:200],
            })

    hit_rate = round(cached_tokens / prompt_tokens * 100.0, 2) if prompt_tokens > 0 else 0.0
    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prefix_cache_hit_rate_pct": hit_rate,
        "sum_case_latency_ms": round(sum(latencies_ms), 1),
        "avg_case_latency_ms": round(statistics.mean(latencies_ms), 1) if latencies_ms else 0.0,
        "p95_case_latency_ms": round(_p95(latencies_ms), 1),
        "by_domain": by_domain,
        "failed_cases": failed_details,
    }


async def run_stage(
    *,
    stage: int,
    stage1_limit: int,
    stage1_json: Path | None,
    concurrency: int,
    rpm: int,
) -> dict[str, Any]:
    all_cases = load_golden_set()
    if stage == 1:
        selected = _stratified_select(all_cases, stage1_limit)
        run_name = f"live-online-stage1-{len(selected)}cases-{datetime.now(timezone.utc):%Y%m%d-%H%M}"
        prev_run_ids: list[int] = []
    else:
        if stage1_json is None or not stage1_json.exists():
            raise ValueError("--stage1-json is required for --stage 2")
        s1 = json.loads(stage1_json.read_text(encoding="utf-8"))
        done_ids = set(s1["selected_case_ids"])
        selected = [c for c in all_cases if c["case_id"] not in done_ids]
        run_name = f"live-online-stage2-{len(selected)}cases-{datetime.now(timezone.utc):%Y%m%d-%H%M}"
        prev_run_ids = [int(s1["run_id"])]

    selected_ids = [c["case_id"] for c in selected]

    coord = CoordinationStore(redis_url=settings.redis_url)
    backend_kind = await coord.startup()
    cache = SingleflightCache(coord)
    policy_service = PolicyService(coord, cache)
    policy_service.start()
    cp_mgr = CheckpointerManager()
    checkpointer = await cp_mgr.startup()
    graph = FinancialAgentGraph(checkpointer=checkpointer, client_cache=cache, policy_service=policy_service)
    llm = QwenLLMClient()
    worker = EvalRunWorker()

    try:
        async with AsyncSessionLocal() as session:
            admin = (await session.execute(select(AppUser).where(AppUser.username == "admin1"))).scalar_one()
            rubrics = load_rubrics()
            empty_metrics = compute_metrics([])
            run = EvalRun(
                name=run_name,
                version_tag="v2-full-agent",
                mode="live_qwen",
                domain_filter=None,
                rubric_version="v1",
                rubric_sha256=rubric_fingerprint(rubrics),
                status="queued",
                total_cases=len(selected_ids),
                metrics_json={"selected_case_ids": selected_ids, "stage": stage, "coordination_backend": backend_kind},
                completed_cases=0,
                failed_cases=0,
                concurrency=concurrency,
                funnel_metrics_json=empty_metrics["funnel_metrics_json"],
                root_cause_json=empty_metrics["root_cause_json"],
                domain_metrics_json={},
                kappa_json=empty_metrics["kappa_json"],
                created_by_user_id=admin.id,
            )
            session.add(run)
            await session.commit()
            await session.refresh(run)
            run_id = run.id

        t0 = time.perf_counter()
        task = worker.enqueue(
            run_id,
            selected,
            version_tag="v2-full-agent",
            mode="live_qwen",
            concurrency=concurrency,
            actor_user_id=admin.id,
            session_factory=AsyncSessionLocal,
            coordination=coord,
            graph=graph,
            llm=llm,
            rate_per_sec=max(0.1, rpm / 60.0),
        )
        await task
        wall_ms = (time.perf_counter() - t0) * 1000.0

        async with AsyncSessionLocal() as session:
            final_run = await session.get(EvalRun, run_id)
            assert final_run is not None
            rows = list(
                (await session.execute(select(EvalCaseResult).where(EvalCaseResult.run_id == run_id).order_by(EvalCaseResult.id)))
                .scalars()
                .all()
            )
            usage_summary = _aggregate_rows(rows)
            speedup = round(usage_summary["sum_case_latency_ms"] / max(1.0, wall_ms), 2)
            funnel = final_run.funnel_metrics_json or {}
            red_rate = float((funnel.get("RED") or {}).get("rate", 1.0))

            result: dict[str, Any] = {
                "stage": stage,
                "run_id": run_id,
                "run_name": final_run.name,
                "status": final_run.status,
                "coordination_backend": backend_kind,
                "concurrency": concurrency,
                "rate_limit_rpm": rpm,
                "selected_case_ids": selected_ids,
                "total_cases": final_run.total_cases,
                "completed_cases": final_run.completed_cases,
                "failed_cases_count": final_run.failed_cases,
                "overall_pass_rate_pct": round(final_run.overall_pass_rate * 100.0, 2),
                "red_pass_rate_pct": round(red_rate * 100.0, 2),
                "wall_time_ms": round(wall_ms, 1),
                "effective_parallel_speedup": speedup,
                "funnel_metrics": funnel,
                "domain_metrics": final_run.domain_metrics_json or {},
                "kappa": final_run.kappa_json or {},
                "red_gate_passed": (final_run.metrics_json or {}).get("red_gate_passed"),
                "usage": usage_summary,
                "client_cache_stats": cache.stats(),
            }

            if stage == 2 and prev_run_ids:
                all_run_ids = prev_run_ids + [run_id]
                all_rows = list(
                    (
                        await session.execute(
                            select(EvalCaseResult)
                            .where(EvalCaseResult.run_id.in_(all_run_ids))
                            .order_by(EvalCaseResult.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                dedup: dict[str, EvalCaseResult] = {}
                for row in all_rows:
                    dedup[row.case_id] = row
                merged = list(dedup.values())
                merged_metrics = compute_metrics(merged)
                merged_funnel = merged_metrics.get("funnel_metrics_json") or {}
                merged_red = float((merged_funnel.get("RED") or {}).get("rate", 1.0))
                result["combined_30_cases"] = {
                    "run_ids": all_run_ids,
                    "total_cases": len(merged),
                    "overall_pass_rate_pct": round(float(merged_metrics.get("overall_pass_rate", 0.0)) * 100.0, 2),
                    "red_pass_rate_pct": round(merged_red * 100.0, 2),
                    "funnel_metrics": merged_funnel,
                    "domain_metrics": merged_metrics.get("domain_metrics_json") or {},
                    "kappa": merged_metrics.get("kappa_json") or {},
                    "usage": _aggregate_rows(merged),
                }

        return result
    finally:
        await worker.shutdown()
        await policy_service.shutdown()
        await coord.shutdown()
        await cp_mgr.shutdown()
        await engine.dispose()


async def export_run(run_id: int | None = None, *, prev_run_ids: list[int] | None = None) -> dict[str, Any]:
    async with AsyncSessionLocal() as session:
        if run_id is None:
            final_run = (
                await session.execute(select(EvalRun).where(EvalRun.mode.in_(("live_qwen", "live"))).order_by(EvalRun.id.desc()).limit(1))
            ).scalar_one()
        else:
            final_run = await session.get(EvalRun, run_id)
            assert final_run is not None
        rows = list(
            (await session.execute(select(EvalCaseResult).where(EvalCaseResult.run_id == final_run.id).order_by(EvalCaseResult.id)))
            .scalars()
            .all()
        )
        usage_summary = _aggregate_rows(rows)
        wall_ms = 0.0
        if final_run.started_at and final_run.finished_at:
            wall_ms = (final_run.finished_at - final_run.started_at).total_seconds() * 1000.0
        speedup = round(usage_summary["sum_case_latency_ms"] / max(1.0, wall_ms), 2) if wall_ms > 0 else 0.0
        funnel = final_run.funnel_metrics_json or {}
        red_rate = float((funnel.get("RED") or {}).get("rate", 1.0))
        res: dict[str, Any] = {
            "stage": (final_run.metrics_json or {}).get("stage", 1),
            "run_id": final_run.id,
            "run_name": final_run.name,
            "status": final_run.status,
            "concurrency": final_run.concurrency,
            "selected_case_ids": (final_run.metrics_json or {}).get("selected_case_ids") or [r.case_id for r in rows],
            "total_cases": final_run.total_cases,
            "completed_cases": final_run.completed_cases,
            "failed_cases_count": final_run.failed_cases,
            "overall_pass_rate_pct": round(final_run.overall_pass_rate * 100.0, 2),
            "red_pass_rate_pct": round(red_rate * 100.0, 2),
            "wall_time_ms": round(wall_ms, 1),
            "effective_parallel_speedup": speedup,
            "funnel_metrics": funnel,
            "domain_metrics": final_run.domain_metrics_json or {},
            "kappa": final_run.kappa_json or {},
            "red_gate_passed": (final_run.metrics_json or {}).get("red_gate_passed"),
            "usage": usage_summary,
        }
        if prev_run_ids:
            all_run_ids = [*prev_run_ids, final_run.id]
            all_rows = list(
                (await session.execute(select(EvalCaseResult).where(EvalCaseResult.run_id.in_(all_run_ids)).order_by(EvalCaseResult.id)))
                .scalars()
                .all()
            )
            dedup: dict[str, EvalCaseResult] = {row.case_id: row for row in all_rows}
            merged = list(dedup.values())
            merged_metrics = compute_metrics(merged)
            merged_funnel = merged_metrics.get("funnel_metrics_json") or {}
            merged_red = float((merged_funnel.get("RED") or {}).get("rate", 1.0))
            res["combined_30_cases"] = {
                "run_ids": all_run_ids,
                "total_cases": len(merged),
                "overall_pass_rate_pct": round(float(merged_metrics.get("overall_pass_rate", 0.0)) * 100.0, 2),
                "red_pass_rate_pct": round(merged_red * 100.0, 2),
                "funnel_metrics": merged_funnel,
                "domain_metrics": merged_metrics.get("domain_metrics_json") or {},
                "kappa": merged_metrics.get("kappa_json") or {},
                "usage": _aggregate_rows(merged),
            }
    await engine.dispose()
    return res


async def run_failed_rerun(
    *,
    parent_run_id: int,
    concurrency: int,
    rpm: int,
) -> dict[str, Any]:
    all_cases_by_id = {c["case_id"]: c for c in load_golden_set()}
    coord = CoordinationStore(redis_url=settings.redis_url)
    backend_kind = await coord.startup()
    cache = SingleflightCache(coord)
    policy_service = PolicyService(coord, cache)
    policy_service.start()
    cp_mgr = CheckpointerManager()
    checkpointer = await cp_mgr.startup()
    graph = FinancialAgentGraph(checkpointer=checkpointer, client_cache=cache, policy_service=policy_service)
    llm = QwenLLMClient()
    worker = EvalRunWorker()

    try:
        async with AsyncSessionLocal() as session:
            parent = await session.get(EvalRun, parent_run_id)
            assert parent is not None
            parent_rows = list(
                (await session.execute(select(EvalCaseResult).where(EvalCaseResult.run_id == parent_run_id).order_by(EvalCaseResult.id)))
                .scalars()
                .all()
            )
            passed_rows = [r for r in parent_rows if r.overall_pass is True]
            failed_ids = [r.case_id for r in parent_rows if r.overall_pass is not True]
            rerun_cases = [all_cases_by_id[cid] for cid in failed_ids if cid in all_cases_by_id]
            selected_ids = (parent.metrics_json or {}).get("selected_case_ids") or [r.case_id for r in parent_rows]

            admin = (await session.execute(select(AppUser).where(AppUser.username == "admin1"))).scalar_one()
            rubrics = load_rubrics()
            empty_metrics = compute_metrics([])
            child = EvalRun(
                name=f"{parent.name}-rerun-failed",
                version_tag=parent.version_tag,
                mode="live_qwen",
                domain_filter=parent.domain_filter,
                rubric_version="v1",
                rubric_sha256=rubric_fingerprint(rubrics),
                status="queued",
                parent_run_id=parent_run_id,
                total_cases=len(selected_ids),
                metrics_json={
                    "selected_case_ids": selected_ids,
                    "cloned_passed_cases": len(passed_rows),
                    "rerun_case_ids": failed_ids,
                    "stage": 1,
                    "coordination_backend": backend_kind,
                },
                completed_cases=len(passed_rows),
                failed_cases=0,
                concurrency=concurrency,
                funnel_metrics_json=empty_metrics["funnel_metrics_json"],
                root_cause_json=empty_metrics["root_cause_json"],
                domain_metrics_json={},
                kappa_json=empty_metrics["kappa_json"],
                created_by_user_id=admin.id,
            )
            session.add(child)
            await session.flush()
            for r in passed_rows:
                session.add(
                    EvalCaseResult(
                        run_id=child.id,
                        case_id=r.case_id,
                        domain=r.domain,
                        query=r.query,
                        query_timestamp=r.query_timestamp,
                        role=r.role,
                        agent_answer=r.agent_answer,
                        expected_route=r.expected_route,
                        actual_route=r.actual_route,
                        layers_json=dict(r.layers_json or {}),
                        overall_pass=r.overall_pass,
                        short_circuit_layer=r.short_circuit_layer,
                        red_triggered=r.red_triggered,
                        quoted_evidence_json=list(r.quoted_evidence_json or []),
                        judge_reason=r.judge_reason,
                        deterministic_flags_json=list(r.deterministic_flags_json or []),
                        root_cause=r.root_cause,
                        human_overall_pass=r.human_overall_pass,
                        latency_ms=r.latency_ms,
                        prompt_tokens=r.prompt_tokens,
                        cached_tokens=r.cached_tokens,
                        trace_json=list(r.trace_json or []),
                        llm_calls_json=list(r.llm_calls_json or []),
                    )
                )
            await session.commit()
            child_id = child.id

        t0 = time.perf_counter()
        task = worker.enqueue(
            child_id,
            rerun_cases,
            version_tag="v2-full-agent",
            mode="live_qwen",
            concurrency=concurrency,
            actor_user_id=admin.id,
            session_factory=AsyncSessionLocal,
            coordination=coord,
            graph=graph,
            llm=llm,
            rate_per_sec=max(0.1, rpm / 60.0),
        )
        await task
        wall_ms = (time.perf_counter() - t0) * 1000.0
        res = await export_run(child_id)
        res["rerun_wall_time_ms"] = round(wall_ms, 1)
        res["cloned_passed_cases"] = len(passed_rows)
        res["executed_failed_cases"] = len(rerun_cases)
        res["llm_calls_saved_pct"] = round(len(passed_rows) / max(1, len(selected_ids)) * 100.0, 1)
        return res
    finally:
        await worker.shutdown()
        await policy_service.shutdown()
        await coord.shutdown()
        await cp_mgr.shutdown()
        await engine.dispose()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", type=int, choices=[1, 2], default=None)
    parser.add_argument("--export-run", type=int, nargs="?", const=-1, default=None)
    parser.add_argument("--rerun-failed", type=int, default=None)
    parser.add_argument("--stage1-limit", type=int, default=10)
    parser.add_argument("--stage1-json", type=str, default=None)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--rpm", type=int, default=24)
    parser.add_argument("--out", type=str, default=None)
    args = parser.parse_args()

    if args.export_run is not None:
        res = await export_run(None if args.export_run == -1 else args.export_run)
    elif args.rerun_failed is not None:
        res = await run_failed_rerun(
            parent_run_id=args.rerun_failed,
            concurrency=args.concurrency,
            rpm=args.rpm,
        )
    else:
        assert args.stage is not None
        res = await run_stage(
            stage=args.stage,
            stage1_limit=args.stage1_limit,
            stage1_json=Path(args.stage1_json) if args.stage1_json else None,
            concurrency=args.concurrency,
            rpm=args.rpm,
        )
    text_out = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text_out, encoding="utf-8")
    print(text_out)


if __name__ == "__main__":
    asyncio.run(main())
