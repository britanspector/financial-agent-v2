"""Asynchronous worker for resuming interrupted LangGraph approvals with CAS safety and SSE notifications."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.graph import FinancialAgentGraph
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import AppUser, ApprovalRequest, ChatMessage
from app.services.audit import AuditService
from app.services.observability import TraceCollector
from app.services.policy_service import PolicyService

MemoryScheduler = Callable[[int, int, str, str], None]


def approval_event_channel(approval_id: int) -> str:
    return f"approval:events:{approval_id}"


def _lease_key(approval_id: int) -> str:
    return f"approval:lease:{approval_id}"


def _approval_snapshot(approval: ApprovalRequest) -> dict[str, Any]:
    return {
        "approval_id": approval.id,
        "status": approval.status,
        "execution_status": approval.execution_status,
        "execution_error": approval.execution_error,
        "retry_count": approval.retry_count,
        "version": approval.version,
        "session_id": approval.session_id,
        "result_message_id": approval.result_message_id,
    }


class ApprovalResumeWorker:
    """Manages background LangGraph resume tasks, failure recording, and restart recovery."""

    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task[dict[str, Any]]] = {}

    def enqueue(
        self,
        approval_id: int,
        *,
        graph: FinancialAgentGraph,
        coordination: CoordinationStore,
        session_factory: async_sessionmaker[AsyncSession],
        memory_scheduler: MemoryScheduler | None = None,
    ) -> asyncio.Task[dict[str, Any]]:
        existing = self._tasks.get(approval_id)
        if existing is not None and not existing.done():
            return existing

        async def _runner() -> dict[str, Any]:
            try:
                return await self.execute_now(
                    approval_id,
                    graph=graph,
                    coordination=coordination,
                    session_factory=session_factory,
                    memory_scheduler=memory_scheduler,
                )
            finally:
                current = self._tasks.get(approval_id)
                if current is asyncio.current_task():
                    self._tasks.pop(approval_id, None)

        task = asyncio.create_task(_runner(), name=f"approval-resume-{approval_id}")
        self._tasks[approval_id] = task
        return task

    async def wait_for(self, approval_id: int, *, timeout: float = 30.0) -> dict[str, Any] | None:
        task = self._tasks.get(approval_id)
        if task is None:
            return None
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def shutdown(self) -> None:
        pending = [task for task in self._tasks.values() if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()

    async def recover_unfinished(
        self,
        *,
        graph: FinancialAgentGraph,
        coordination: CoordinationStore,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> list[int]:
        """Re-enqueue approvals left in queued/running state after a server crash or restart."""
        async with session_factory() as session:
            candidates = list(await session.scalars(
                select(ApprovalRequest.id)
                .where(
                    ApprovalRequest.status.in_(("approved", "rejected")),
                    ApprovalRequest.execution_status.in_(("queued", "running")),
                )
                .order_by(ApprovalRequest.id)
            ))
        recovered = []
        for approval_id in candidates:
            try:
                async with coordination.distributed_lock(_lease_key(approval_id)) as token:
                    if token is None:
                        continue
                    async with session_factory() as session:
                        row = await session.get(ApprovalRequest, approval_id)
                        if row is None or row.execution_status not in {"queued", "running"}:
                            continue
                        if row.execution_status == "running":
                            row.execution_status = "queued"
                            row.version += 1
                            await session.commit()
                        recovered.append(approval_id)
            except CoordinationUnavailableError:
                break
        for approval_id in recovered:
            self.enqueue(
                approval_id,
                graph=graph,
                coordination=coordination,
                session_factory=session_factory,
            )
        return recovered

    async def execute_now(
        self,
        approval_id: int,
        *,
        graph: FinancialAgentGraph,
        coordination: CoordinationStore,
        session_factory: async_sessionmaker[AsyncSession],
        memory_scheduler: MemoryScheduler | None = None,
    ) -> dict[str, Any]:
        """Atomically claim a queued approval, resume the LangGraph thread, and persist outcome."""
        async with coordination.worker_lease(_lease_key(approval_id)) as token:
            if token is None:
                return {"skipped": True, "reason": "execution_lock_held"}

            async with session_factory() as session:
                approval = await session.get(ApprovalRequest, approval_id)
                if approval is None:
                    return {"skipped": True, "reason": "not_found"}
                if approval.execution_status != "queued":
                    return {"skipped": True, "reason": f"execution_status={approval.execution_status}"}

                claim = await session.execute(
                    update(ApprovalRequest)
                    .where(
                        ApprovalRequest.id == approval_id,
                        ApprovalRequest.execution_status == "queued",
                        ApprovalRequest.version == approval.version,
                    )
                    .values(
                        execution_status="running",
                        execution_error=None,
                        version=ApprovalRequest.version + 1,
                    )
                )
                if claim.rowcount == 0:
                    await session.rollback()
                    return {"skipped": True, "reason": "cas_conflict"}
                await session.commit()
                await session.refresh(approval)

                await coordination.publish_event(
                    approval_event_channel(approval_id),
                    {"event": "running", **_approval_snapshot(approval)},
                )

                collector = await TraceCollector.start(
                    "approval_resume", "financial_agent.resume", session=session,
                    policy_service=getattr(graph, "policy_service", None) or PolicyService(coordination),
                    approval_request_id=approval_id, session_id=approval.session_id, thread_id=approval.thread_id,
                    metadata={"decision": approval.status},
                )
                resume_committed = False
                try:
                    if not approval.thread_id:
                        raise RuntimeError("Approval has no resumable graph thread")
                    requester = await session.get(AppUser, approval.requester_id)
                    if requester is None:
                        raise RuntimeError("Approval requester no longer exists")

                    collector.attach_user(requester)
                    with collector.activate():
                        state = await graph.resume(
                            approval.thread_id,
                            {
                                "decision": approval.status,
                                "approval_id": approval.id,
                                "decision_note": approval.decision_note,
                                "edited_arguments": approval.edited_arguments_json,
                            },
                            user=requester,
                            session=session,
                        )
                    collector.apply_state(state)
                    state["trace_id"] = collector.trace_id
                    if state.get("interrupted"):
                        raise RuntimeError("Graph remained interrupted after approval decision")

                    final_message = await _persist_resume_messages(session, approval, state)
                    approval.execution_status = "completed"
                    approval.execution_error = None
                    approval.result_message_id = final_message.id if final_message else None
                    approval.version += 1
                    await AuditService.record(
                        session,
                        approval.approver_id,
                        "approval_resume_completed",
                        f"approval_request:{approval.id}",
                        approval.status.upper(),
                        {
                            "approval_id": approval.id,
                            "retry_count": approval.retry_count,
                            "message_id": approval.result_message_id,
                            "thread_id": approval.thread_id,
                        },
                    )
                    await session.commit()
                    resume_committed = True
                    await session.refresh(approval)
                    await collector.persist(session_factory, message_id=approval.result_message_id)

                    if final_message is not None and memory_scheduler is not None and approval.session_id is not None:
                        memory_scheduler(
                            requester.id,
                            approval.session_id,
                            str(state.get("message", "")),
                            final_message.content,
                        )

                    event_payload = {
                        "event": "completed",
                        **_approval_snapshot(approval),
                        "answer_preview": (state.get("answer", "") or "")[:300],
                        "evidence_count": len(state.get("evidence_map", {}) or {}),
                    }
                    await coordination.publish_event(approval_event_channel(approval_id), event_payload)
                    return {
                        "approval_id": approval.id,
                        "execution_status": "completed",
                        "message_id": final_message.id if final_message else None,
                        "state": state,
                    }
                except Exception as exc:
                    await session.rollback()
                    error_text = f"{type(exc).__name__}: {exc}"[:1000]
                    if not resume_committed:
                        collector.fail(exc)
                        await collector.persist(session_factory)
                    failed_approval = await session.get(ApprovalRequest, approval_id)
                    if failed_approval is not None:
                        failed_approval.execution_status = "failed"
                        failed_approval.execution_error = error_text
                        failed_approval.version += 1
                        await _mark_pending_message_execution(
                            session,
                            failed_approval,
                            execution_status="failed",
                            execution_error=error_text,
                        )
                        await AuditService.record(
                            session,
                            failed_approval.approver_id,
                            "approval_resume_failed",
                            f"approval_request:{failed_approval.id}",
                            "FAILED",
                            {
                                "approval_id": failed_approval.id,
                                "retry_count": failed_approval.retry_count,
                                "error": error_text,
                                "thread_id": failed_approval.thread_id,
                            },
                        )
                        await session.commit()
                        await session.refresh(failed_approval)
                        await coordination.publish_event(
                            approval_event_channel(approval_id),
                            {"event": "failed", **_approval_snapshot(failed_approval)},
                        )
                    return {
                        "approval_id": approval_id,
                        "execution_status": "failed",
                        "error": error_text,
                    }


async def _mark_pending_message_execution(
    session: AsyncSession,
    approval: ApprovalRequest,
    *,
    execution_status: str,
    execution_error: str | None = None,
) -> None:
    if approval.session_id is None:
        return
    messages = list((await session.execute(
        select(ChatMessage)
        .where(ChatMessage.session_id == approval.session_id, ChatMessage.role == "assistant")
        .order_by(ChatMessage.id.desc())
    )).scalars())
    pending_message = next(
        (
            message for message in messages
            if message.metadata_json.get("approval_id") == approval.id
            and message.metadata_json.get("status") == "pending_approval"
        ),
        None,
    )
    if pending_message is not None:
        metadata = dict(pending_message.metadata_json)
        metadata["approval"] = {
            **metadata.get("approval", {}),
            "status": approval.status,
            "execution_status": execution_status,
            "execution_error": execution_error,
            "retry_count": approval.retry_count,
        }
        pending_message.metadata_json = metadata


async def _persist_resume_messages(
    session: AsyncSession,
    approval: ApprovalRequest,
    state: dict[str, Any],
) -> ChatMessage | None:
    if approval.session_id is None:
        return None
    await _mark_pending_message_execution(session, approval, execution_status="completed", execution_error=None)

    # Idempotently avoid inserting a second completed assistant message if already persisted.
    existing_rows = list((await session.execute(
        select(ChatMessage)
        .where(ChatMessage.session_id == approval.session_id, ChatMessage.role == "assistant")
        .order_by(ChatMessage.id.desc())
    )).scalars())
    existing_final = next(
        (
            message for message in existing_rows
            if message.metadata_json.get("approval_id") == approval.id
            and message.metadata_json.get("status") == "completed"
        ),
        None,
    )
    if existing_final is not None:
        existing_final.metadata_json = {**existing_final.metadata_json, "trace_id": state.get("trace_id")}
        return existing_final

    final_message = ChatMessage(
        session_id=approval.session_id,
        role="assistant",
        content=state.get("answer", ""),
        metadata_json={
            "trace_id": state.get("trace_id"),
            "status": "completed",
            "evidence": state.get("evidence_map", {}),
            "trace": state.get("trace", []),
            "usage": state.get("usage", {}),
            "guard_flags": state.get("guard_flags", []),
            "llm_calls": state.get("llm_calls", []),
            "context_metrics": state.get("context_metrics", {}),
            "trace_edges": state.get("trace_edges", []),
            "approval_id": approval.id,
            "approval_decision": approval.status,
        },
    )
    session.add(final_message)
    await session.flush()
    return final_message
