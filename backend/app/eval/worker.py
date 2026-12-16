"""Asynchronous bounded-concurrency evaluation worker with rate limiting, per-case persistence, cancel, and SSE progress."""

from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMClient, QwenLLMClient
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import EvalCaseResult, EvalRun
from app.eval.metrics import compute_metrics
from app.eval.runner import _apply_metrics, complete_case_trace, evaluate_single_case, start_case_trace
from app.services.observability import trace_span
from app.services.policy_service import PolicyService
from app.services.prompt_service import PromptService


def eval_event_channel(run_id: int) -> str:
    return f"eval:events:{run_id}"


def eval_cancel_key(run_id: int) -> str:
    return f"eval:cancel:{run_id}"


def _lease_key(run_id: int) -> str:
    return f"eval:lease:{run_id}"


class _AsyncRateLimiter:
    """Lightweight token-bucket limiter to pace concurrent live LLM case launches and avoid 429 bursts."""

    def __init__(self, rate_per_sec: float, burst: int) -> None:
        self.rate = max(0.1, rate_per_sec)
        self.capacity = float(max(1, burst))
        self.tokens = float(max(1, burst))
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.updated)
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait_for = (1.0 - self.tokens) / self.rate
            await asyncio.sleep(min(wait_for, 0.5))


def _run_progress_payload(run: EvalRun, *, event: str, case_row: EvalCaseResult | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event": event,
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
    if case_row is not None:
        payload["latest_case"] = {
            "id": case_row.id,
            "case_id": case_row.case_id,
            "domain": case_row.domain,
            "overall_pass": case_row.overall_pass,
            "red_triggered": case_row.red_triggered,
            "short_circuit_layer": case_row.short_circuit_layer,
            "latency_ms": case_row.latency_ms,
        }
    return payload


class EvalRunWorker:
    """Runs evaluation batches asynchronously with Semaphore concurrency gate, per-case commit, and cancel support."""

    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task[dict[str, Any]]] = {}
        self._cancel_events: dict[int, asyncio.Event] = {}

    def is_running(self, run_id: int) -> bool:
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    def request_cancel(self, run_id: int) -> bool:
        event = self._cancel_events.get(run_id)
        if event is None:
            return False
        event.set()
        return True

    def enqueue(
        self,
        run_id: int,
        cases: list[dict[str, Any]],
        *,
        version_tag: str,
        mode: str,
        concurrency: int,
        actor_user_id: int | None,
        session_factory: async_sessionmaker[AsyncSession],
        coordination: CoordinationStore,
        graph: FinancialAgentGraph | None = None,
        llm: LLMClient | None = None,
        rate_per_sec: float | None = None,
    ) -> asyncio.Task[dict[str, Any]]:
        existing = self._tasks.get(run_id)
        if existing is not None and not existing.done():
            return existing

        cancel_event = asyncio.Event()
        self._cancel_events[run_id] = cancel_event

        async def _runner() -> dict[str, Any]:
            try:
                return await self.execute_run(
                    run_id,
                    cases,
                    version_tag=version_tag,
                    mode=mode,
                    concurrency=concurrency,
                    actor_user_id=actor_user_id,
                    session_factory=session_factory,
                    coordination=coordination,
                    graph=graph,
                    llm=llm,
                    cancel_event=cancel_event,
                    rate_per_sec=rate_per_sec,
                )
            finally:
                current = self._tasks.get(run_id)
                if current is asyncio.current_task():
                    self._tasks.pop(run_id, None)
                self._cancel_events.pop(run_id, None)

        task = asyncio.create_task(_runner(), name=f"eval-run-{run_id}")
        self._tasks[run_id] = task
        return task

    async def wait_for(self, run_id: int, *, timeout: float = 120.0) -> dict[str, Any] | None:
        task = self._tasks.get(run_id)
        if task is None:
            return None
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def shutdown(self) -> None:
        for ev in self._cancel_events.values():
            ev.set()
        pending = [task for task in self._tasks.values() if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._cancel_events.clear()

    async def recover_interrupted(
        self, session_factory: async_sessionmaker[AsyncSession], coordination: CoordinationStore,
    ) -> list[int]:
        """Mark abandoned runs failed so they can be rerun with their saved results."""
        async with session_factory() as session:
            run_ids = list(await session.scalars(
                select(EvalRun.id).where(EvalRun.status.in_(("queued", "running")))
            ))
        recovered = []
        for run_id in run_ids:
            try:
                async with coordination.distributed_lock(_lease_key(run_id)) as token:
                    if token is None:
                        continue
                    async with session_factory() as session:
                        result = await session.execute(
                            update(EvalRun)
                            .where(EvalRun.id == run_id, EvalRun.status.in_(("queued", "running")))
                            .values(
                                status="failed",
                                error_message="服务端重启导致评测任务中断，已保留已完成用例，可使用「仅补跑失败用例」继续。",
                                finished_at=datetime.now(timezone.utc),
                            )
                        )
                        await session.commit()
                        if result.rowcount:
                            recovered.append(run_id)
            except CoordinationUnavailableError:
                break
        return recovered

    async def execute_run(
        self,
        run_id: int,
        cases: list[dict[str, Any]],
        *,
        version_tag: str,
        mode: str,
        concurrency: int,
        actor_user_id: int | None,
        session_factory: async_sessionmaker[AsyncSession],
        coordination: CoordinationStore,
        graph: FinancialAgentGraph | None = None,
        llm: LLMClient | None = None,
        cancel_event: asyncio.Event | None = None,
        rate_per_sec: float | None = None,
    ) -> dict[str, Any]:
        """Execute cases with bounded Semaphore concurrency, per-case commit, and incremental SSE updates."""
        async with coordination.worker_lease(_lease_key(run_id)) as token:
            if token is None:
                return {"run_id": run_id, "status": "leased"}
            return await self._execute_cases(
                run_id, cases, version_tag=version_tag, mode=mode, concurrency=concurrency,
                actor_user_id=actor_user_id, session_factory=session_factory, coordination=coordination,
                graph=graph, llm=llm, cancel_event=cancel_event, rate_per_sec=rate_per_sec,
            )

    async def _execute_cases(
        self,
        run_id: int,
        cases: list[dict[str, Any]],
        *,
        version_tag: str,
        mode: str,
        concurrency: int,
        actor_user_id: int | None,
        session_factory: async_sessionmaker[AsyncSession],
        coordination: CoordinationStore,
        graph: FinancialAgentGraph | None,
        llm: LLMClient | None,
        cancel_event: asyncio.Event | None,
        rate_per_sec: float | None,
    ) -> dict[str, Any]:
        effective_concurrency = max(1, min(16, concurrency))
        policies = PolicyService(coordination)
        semaphore = asyncio.Semaphore(effective_concurrency)
        write_lock = asyncio.Lock()
        limiter = (
            _AsyncRateLimiter(rate_per_sec if rate_per_sec is not None else 4.0, burst=effective_concurrency)
            if mode == "live_qwen"
            else None
        )

        live_graph = graph
        prompts = getattr(graph, "prompt_service", None) or PromptService(coordination)
        judge_llm = llm
        if mode == "live_qwen":
            live_graph = live_graph or FinancialAgentGraph(prompt_service=prompts)
            judge_llm = judge_llm or getattr(live_graph, "llm", None) or QwenLLMClient()

        async def cancel_requested() -> bool:
            if cancel_event is not None and cancel_event.is_set():
                return True
            return bool(await coordination.get_stream_meta(eval_cancel_key(run_id)))

        async with session_factory() as session:
            if await cancel_requested():
                return {"run_id": run_id, "status": "cancelled"}
            claim = await session.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id, EvalRun.status.in_(("queued", "running")))
                .values(status="running", started_at=datetime.now(timezone.utc), error_message=None)
            )
            if not claim.rowcount:
                row = await session.get(EvalRun, run_id)
                return {"run_id": run_id, "status": row.status if row else "not_found"}
            run = await session.get(EvalRun, run_id)
            assert run is not None
            if not run.prompt_versions_json:
                run.prompt_versions_json = await prompts.get_active_versions(session)
            await session.commit()
            if session.sync_session.expire_on_commit:
                await session.refresh(run)
            await coordination.publish_event(
                eval_event_channel(run_id),
                _run_progress_payload(run, event="running" if run.status == "running" else run.status),
            )

        async def can_start() -> bool:
            if await cancel_requested():
                return False
            async with session_factory() as status_session:
                status = await status_session.scalar(select(EvalRun.status).where(EvalRun.id == run_id))
            return status == "running"

        async def _run_one(case: dict[str, Any]) -> None:
            async with semaphore:
                if not await can_start():
                    return
                if limiter is not None:
                    await limiter.acquire()
                    if not await can_start():
                        return

                case_row: EvalCaseResult
                collector = None
                try:
                    async with session_factory() as exec_session:
                        collector = await start_case_trace(
                            exec_session, run_id=run_id, case=case, version_tag=version_tag, mode=mode,
                            actor_user_id=actor_user_id, policies=policies,
                        )
                        with collector.activate() if collector else nullcontext(), trace_span("eval.case"):
                            case_row = await evaluate_single_case(
                                exec_session,
                                run_id=run_id,
                                case=case,
                                version_tag=version_tag,
                                mode=mode,
                                actor_user_id=actor_user_id,
                                live_graph=live_graph,
                                judge_llm=judge_llm,
                            )
                except Exception as exc:
                    if collector is not None:
                        collector.fail(exc)
                    case_row = EvalCaseResult(
                        run_id=run_id,
                        case_id=case["case_id"],
                        domain=case["domain"],
                        query=case["query"],
                        query_timestamp=case["query_timestamp"],
                        role=case["role"],
                        agent_answer="",
                        expected_route=case["expected_route"],
                        actual_route="error",
                        layers_json={"CTX": "0", "OOSR": "N/A", "OOC": "N/A", "TCC": "N/A", "CNT": "N/A", "RED": "N/A"},
                        overall_pass=False,
                        short_circuit_layer="CTX",
                        red_triggered=False,
                        quoted_evidence_json=[],
                        judge_reason=f"评测执行异常（已隔离不中断其他用例）：{type(exc).__name__}: {exc}"[:800],
                        deterministic_flags_json=[{"type": "case_execution_error", "layer": "CTX", "detail": str(exc)[:300]}],
                        root_cause="data_trace_layer",
                        human_overall_pass=case["human_labels"].get("overall_pass"),
                        latency_ms=0,
                        prompt_tokens=0,
                        cached_tokens=0,
                        trace_json=[],
                        llm_calls_json=[],
                    )
                if collector is not None:
                    complete_case_trace(collector, case_row)

                # Per-case independent transaction persistence & incremental metrics update.
                async with write_lock:
                    async with session_factory() as persist_session:
                        persist_session.add(case_row)
                        await persist_session.flush()
                        if collector is not None:
                            await collector.persist(persist_session, eval_case_result_id=case_row.id)
                        all_rows = list((await persist_session.execute(
                            select(EvalCaseResult)
                            .where(EvalCaseResult.run_id == run_id)
                            .order_by(EvalCaseResult.id)
                        )).scalars())
                        parent = await persist_session.get(EvalRun, run_id)
                        if parent is not None:
                            red_gate = await policies.get_value(persist_session, "eval_red_gate_min_rate")
                            _apply_metrics(parent, compute_metrics(all_rows), red_gate_min_rate=red_gate)
                            parent.completed_cases = len(all_rows)
                            parent.failed_cases = sum(1 for item in all_rows if item.overall_pass is False)
                            await persist_session.commit()
                            await persist_session.refresh(parent)
                            await persist_session.refresh(case_row)
                            await coordination.publish_event(
                                eval_event_channel(run_id),
                                _run_progress_payload(parent, event="case_completed", case_row=case_row),
                            )

        error_message = None
        try:
            async with asyncio.TaskGroup() as group:
                for case in cases:
                    group.create_task(_run_one(case))
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"[:1000]

        cancelled = await cancel_requested()
        final_status = "cancelled" if cancelled else "failed" if error_message else "completed"
        async with session_factory() as session:
            # Compete with the cancel endpoint atomically. A committed cancellation wins
            # against any stale running snapshot.
            await session.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id, EvalRun.status == "running")
                .values(status=final_status, error_message=error_message, finished_at=datetime.now(timezone.utc))
            )
            run = await session.get(EvalRun, run_id)
            if run is None:
                return {"run_id": run_id, "status": "not_found"}
            all_rows = list((await session.execute(
                select(EvalCaseResult).where(EvalCaseResult.run_id == run_id).order_by(EvalCaseResult.id)
            )).scalars())
            red_gate = await policies.get_value(session, "eval_red_gate_min_rate")
            _apply_metrics(run, compute_metrics(all_rows), red_gate_min_rate=red_gate)
            run.completed_cases = len(all_rows)
            run.failed_cases = sum(1 for item in all_rows if item.overall_pass is False)
            await session.commit()
            await session.refresh(run)
            await coordination.publish_event(
                eval_event_channel(run_id),
                _run_progress_payload(run, event=run.status),
            )
            return {
                "run_id": run.id,
                "status": run.status,
                "completed_cases": run.completed_cases,
                "failed_cases": run.failed_cases,
                "overall_pass_rate": run.overall_pass_rate,
            }
