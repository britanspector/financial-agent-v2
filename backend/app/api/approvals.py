"""Human approval, concurrency-safe async resume, compensation retry, SSE status, and risk-ticket endpoints."""

from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
import json
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette.sse import EventSourceResponse

from app.agent.graph import FinancialAgentGraph
from app.agent.tools import validate_risk_ticket_approval
from app.api.chat import _schedule_memory_extraction
from app.api.deps import current_user
from app.core.rbac import PolicyDecision, authorize
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import AppUser, ApprovalRequest, ChatMessage, RiskAlertTicket
from app.db.session import AsyncSessionLocal, get_session, session_factory_from
from app.schemas import ApprovalDecisionIn, ApprovalDecisionResponse, ApprovalOut, RiskAlertTicketOut
from app.services.approval_worker import ApprovalResumeWorker, _approval_snapshot, approval_event_channel
from app.services.audit import AuditService

from app.services.sse import with_heartbeats

SSE_HEARTBEAT_SECONDS = 15.0

router = APIRouter(prefix="/api", tags=["approvals"])


def _graph(request: Request) -> FinancialAgentGraph:
    graph = getattr(request.app.state, "agent_graph", None)
    if graph is None:
        raise RuntimeError("agent graph is not initialized")
    return graph


def _coordination(request: Request) -> CoordinationStore:
    store = getattr(request.app.state, "coordination", None)
    if store is None:
        store = CoordinationStore(redis_url="")
        request.app.state.coordination = store
    return store


def _worker(request: Request) -> ApprovalResumeWorker:
    worker = getattr(request.app.state, "approval_worker", None)
    if worker is None:
        worker = ApprovalResumeWorker()
        request.app.state.approval_worker = worker
    return worker


def _session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return getattr(request.app.state, "session_factory", AsyncSessionLocal)


@asynccontextmanager
async def _decision_lock(coordination: CoordinationStore, approval_id: int):
    try:
        async with coordination.distributed_lock(f"lock:approval:decide:{approval_id}") as token:
            yield token
    except CoordinationUnavailableError as exc:
        raise HTTPException(503, detail=str(exc)) from exc


def _can_view(approval: ApprovalRequest, user: AppUser) -> bool:
    return user.role in {"compliance", "admin"} or approval.requester_id == user.id


def _approval_dict(
    approval: ApprovalRequest,
    users: dict[int, AppUser],
) -> dict[str, Any]:
    requester = users.get(approval.requester_id)
    approver = users.get(approval.approver_id) if approval.approver_id is not None else None
    return {
        "id": approval.id,
        "requester_id": approval.requester_id,
        "requester_username": requester.username if requester else None,
        "requester_role": requester.role if requester else None,
        "scope": approval.scope,
        "client_id": approval.client_id,
        "reason": approval.reason,
        "status": approval.status,
        "thread_id": approval.thread_id,
        "session_id": approval.session_id,
        "approval_type": approval.approval_type,
        "tool_name": approval.tool_name,
        "arguments_json": approval.arguments_json,
        "summary": approval.summary,
        "approver_id": approval.approver_id,
        "approver_username": approver.username if approver else None,
        "decision_note": approval.decision_note,
        "decided_at": approval.decided_at,
        "version": approval.version,
        "execution_status": approval.execution_status,
        "execution_error": approval.execution_error,
        "retry_count": approval.retry_count,
        "result_message_id": approval.result_message_id,
        "created_at": approval.created_at,
    }


async def _users_for_approvals(
    session: AsyncSession,
    approvals: list[ApprovalRequest],
) -> dict[int, AppUser]:
    ids = {item.requester_id for item in approvals}
    ids.update(item.approver_id for item in approvals if item.approver_id is not None)
    if not ids:
        return {}
    rows = (await session.execute(select(AppUser).where(AppUser.id.in_(ids)))).scalars()
    return {item.id: item for item in rows}


def _build_decision_response(
    approval_dict: dict[str, Any],
    *,
    session_id: int | None,
    execution_status: str,
    idempotent_replay: bool = False,
    message_id: int | None = None,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = state or {}
    return {
        "approval": approval_dict,
        "accepted": True,
        "idempotent_replay": idempotent_replay,
        "execution_status": execution_status,
        "session_id": session_id,
        "message_id": message_id,
        "answer": state.get("answer", ""),
        "evidence": state.get("evidence_map", {}),
        "trace": state.get("trace", []),
        "usage": state.get("usage", {}),
        "guard_flags": state.get("guard_flags", []),
        "llm_calls": state.get("llm_calls", []),
        "context_metrics": state.get("context_metrics", {}),
        "trace_edges": state.get("trace_edges", []),
    }


async def _response_from_persisted_approval(
    session: AsyncSession,
    approval: ApprovalRequest,
    *,
    idempotent_replay: bool,
) -> dict[str, Any]:
    users = await _users_for_approvals(session, [approval])
    approval_dict = _approval_dict(approval, users)
    state_like: dict[str, Any] = {}
    if approval.result_message_id is not None:
        msg = await session.get(ChatMessage, approval.result_message_id)
        if msg is not None:
            meta = msg.metadata_json or {}
            state_like = {
                "answer": msg.content,
                "evidence_map": meta.get("evidence", {}),
                "trace": meta.get("trace", []),
                "usage": meta.get("usage", {}),
                "guard_flags": meta.get("guard_flags", []),
                "llm_calls": meta.get("llm_calls", []),
                "context_metrics": meta.get("context_metrics", {}),
                "trace_edges": meta.get("trace_edges", []),
            }
    return _build_decision_response(
        approval_dict,
        session_id=approval.session_id,
        execution_status=approval.execution_status,
        idempotent_replay=idempotent_replay,
        message_id=approval.result_message_id,
        state=state_like,
    )


@router.get("/approvals", response_model=list[ApprovalOut])
async def list_approvals(
    status: Literal["pending", "approved", "rejected"] | None = None,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    query = select(ApprovalRequest)
    if user.role == "advisor":
        query = query.where(ApprovalRequest.requester_id == user.id)
    elif user.role not in {"compliance", "admin"}:
        raise HTTPException(403, detail="Approval access denied")
    if status is not None:
        query = query.where(ApprovalRequest.status == status)
    approvals = list((await session.execute(query.order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc()))).scalars())
    users = await _users_for_approvals(session, approvals)
    return [_approval_dict(item, users) for item in approvals]


@router.get("/approvals/{approval_id}", response_model=ApprovalOut)
async def get_approval(
    approval_id: int,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    approval = await session.get(ApprovalRequest, approval_id)
    if approval is None:
        raise HTTPException(404, detail="Approval not found")
    if not _can_view(approval, user):
        raise HTTPException(403, detail="Approval access denied")
    users = await _users_for_approvals(session, [approval])
    return _approval_dict(approval, users)


@router.post("/approvals/{approval_id}/decide", response_model=ApprovalDecisionResponse)
async def decide_approval(
    approval_id: int,
    payload: ApprovalDecisionIn,
    request: Request,
    wait: bool = Query(default=False, description="Set true to wait synchronously for graph resume completion."),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    policy = authorize(user.role, "approve:requests", allowed_client_ids=user.allowed_client_ids)
    if policy.decision != PolicyDecision.ALLOW:
        raise HTTPException(403, detail={"policy_decision": policy.decision.value, "reason": policy.reason})

    coordination = _coordination(request)
    worker = _worker(request)
    idem_cache_key = f"idem:approval:decide:{approval_id}:{user.id}:{idempotency_key.strip()}" if idempotency_key and idempotency_key.strip() else None

    # Layer 1: Redis Idempotency fast-path for weak-network client retries.
    if idem_cache_key:
        cached = await coordination.get_idempotency(idem_cache_key)
        if cached is not None:
            fresh = await session.get(ApprovalRequest, approval_id)
            if fresh is not None:
                return await _response_from_persisted_approval(session, fresh, idempotent_replay=True)
            cached["idempotent_replay"] = True
            return cached

    # Layer 2: Redis SETNX+TTL distributed mutex (Lua compare-and-delete on exit).
    async with _decision_lock(coordination, approval_id) as lock_token:
        if lock_token is None:
            raise HTTPException(409, detail="Approval is currently being processed by another request")

        # Re-check idempotency after acquiring lock in case a concurrent duplicate just finished.
        if idem_cache_key:
            cached = await coordination.get_idempotency(idem_cache_key)
            if cached is not None:
                fresh = await session.get(ApprovalRequest, approval_id)
                if fresh is not None:
                    return await _response_from_persisted_approval(session, fresh, idempotent_replay=True)
                cached["idempotent_replay"] = True
                return cached

        approval = await session.get(ApprovalRequest, approval_id)
        if approval is None:
            raise HTTPException(404, detail="Approval not found")
        if approval.status != "pending":
            if idempotency_key and approval.idempotency_key == idempotency_key.strip() and approval.approver_id == user.id:
                return await _response_from_persisted_approval(session, approval, idempotent_replay=True)
            raise HTTPException(409, detail="Approval already decided")
        if not approval.thread_id:
            raise HTTPException(409, detail="Approval has no resumable graph thread")

        if payload.decision == "approved":
            try:
                validate_risk_ticket_approval((approval.arguments_json or {}).get("tasks", []), payload.edited_arguments)
            except ValidationError as exc:
                fields = ", ".join(str(error["loc"][0]) for error in exc.errors())
                raise HTTPException(422, detail=f"请补全或修正风险工单参数：{fields}") from exc
            except ValueError as exc:
                raise HTTPException(422, detail=str(exc)) from exc

        # Layer 3: Database CAS optimistic lock (atomic WHERE status='pending' AND version=expected).
        decided_at = datetime.now(timezone.utc)
        clean_idem = idempotency_key.strip()[:128] if idempotency_key and idempotency_key.strip() else None
        cas_result = await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.status == "pending",
                ApprovalRequest.version == approval.version,
            )
            .values(
                status=payload.decision,
                approver_id=user.id,
                decision_note=payload.decision_note,
                decided_at=decided_at,
                execution_status="queued",
                execution_error=None,
                idempotency_key=clean_idem,
                edited_arguments_json=payload.edited_arguments,
                version=ApprovalRequest.version + 1,
            )
        )
        if cas_result.rowcount == 0:
            await session.rollback()
            raise HTTPException(409, detail="Approval already decided (optimistic lock conflict)")

        await AuditService.record(
            session,
            user.id,
            "approval_decided",
            f"approval_request:{approval.id}",
            payload.decision.upper(),
            {
                "approval_id": approval.id,
                "decision": payload.decision,
                "decision_note": payload.decision_note,
                "requester_id": approval.requester_id,
                "thread_id": approval.thread_id,
                "idempotency_key": clean_idem,
                "async_mode": not wait,
            },
        )
        await session.commit()
        await session.refresh(approval)

        users = await _users_for_approvals(session, [approval])
        approval_dict = _approval_dict(approval, users)
        queued_response = _build_decision_response(
            approval_dict,
            session_id=approval.session_id,
            execution_status="queued",
            idempotent_replay=False,
        )
        if idem_cache_key:
            await coordination.set_idempotency(idem_cache_key, queued_response)

    await coordination.publish_event(
        approval_event_channel(approval_id),
        {
            "event": "queued",
            "approval_id": approval.id,
            "status": approval.status,
            "execution_status": "queued",
            "execution_error": None,
            "retry_count": approval.retry_count,
            "version": approval.version,
            "session_id": approval.session_id,
            "result_message_id": None,
        },
    )

    def _schedule_memory(uid: int, sid: int, user_msg: str, assistant_ans: str) -> None:
        _schedule_memory_extraction(
            request,
            user_id=uid,
            session_id=sid,
            user_message=user_msg,
            assistant_answer=assistant_ans,
        )

    # Layer 4: Async background worker decoupling (default <80ms) or optional sync wait=true.
    if wait:
        outcome = await worker.execute_now(
            approval.id,
            graph=_graph(request),
            coordination=coordination,
            session_factory=_session_factory(request),
            memory_scheduler=_schedule_memory,
        )
        if outcome.get("execution_status") == "failed":
            raise HTTPException(502, detail=f"Approval resume failed: {outcome.get('error')}")
        session.expire_all()
        refreshed = await session.get(ApprovalRequest, approval_id)
        assert refreshed is not None
        users = await _users_for_approvals(session, [refreshed])
        return _build_decision_response(
            _approval_dict(refreshed, users),
            session_id=refreshed.session_id,
            execution_status=refreshed.execution_status,
            message_id=outcome.get("message_id"),
            state=outcome.get("state"),
        )

    worker.enqueue(
        approval.id,
        graph=_graph(request),
        coordination=coordination,
        session_factory=_session_factory(request),
        memory_scheduler=_schedule_memory,
    )
    return queued_response


@router.post("/approvals/{approval_id}/retry", response_model=ApprovalDecisionResponse)
async def retry_approval_execution(
    approval_id: int,
    request: Request,
    wait: bool = Query(default=False, description="Set true to wait synchronously for retry completion."),
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Compensation endpoint: retry background LangGraph resume for a failed approval without altering the decision."""
    policy = authorize(user.role, "approve:requests", allowed_client_ids=user.allowed_client_ids)
    if policy.decision != PolicyDecision.ALLOW:
        raise HTTPException(403, detail={"policy_decision": policy.decision.value, "reason": policy.reason})

    coordination = _coordination(request)
    worker = _worker(request)

    async with _decision_lock(coordination, approval_id) as lock_token:
        if lock_token is None:
            raise HTTPException(409, detail="Approval is currently being processed by another request")

        approval = await session.get(ApprovalRequest, approval_id)
        if approval is None:
            raise HTTPException(404, detail="Approval not found")
        if approval.status not in {"approved", "rejected"}:
            raise HTTPException(409, detail="Approval has not been decided yet")
        if approval.execution_status != "failed":
            raise HTTPException(409, detail=f"Only failed executions can be retried (current={approval.execution_status})")

        cas = await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.execution_status == "failed",
                ApprovalRequest.version == approval.version,
            )
            .values(
                execution_status="queued",
                execution_error=None,
                retry_count=ApprovalRequest.retry_count + 1,
                version=ApprovalRequest.version + 1,
            )
        )
        if cas.rowcount == 0:
            await session.rollback()
            raise HTTPException(409, detail="Retry conflict: approval state changed concurrently")

        await AuditService.record(
            session,
            user.id,
            "approval_retry_requested",
            f"approval_request:{approval.id}",
            "RETRY",
            {
                "approval_id": approval.id,
                "previous_retry_count": approval.retry_count,
                "thread_id": approval.thread_id,
            },
        )
        await session.commit()
        await session.refresh(approval)

    await coordination.publish_event(
        approval_event_channel(approval_id),
        {
            "event": "queued",
            "approval_id": approval.id,
            "status": approval.status,
            "execution_status": "queued",
            "execution_error": None,
            "retry_count": approval.retry_count,
            "version": approval.version,
            "session_id": approval.session_id,
            "result_message_id": approval.result_message_id,
        },
    )

    def _schedule_memory(uid: int, sid: int, user_msg: str, assistant_ans: str) -> None:
        _schedule_memory_extraction(
            request,
            user_id=uid,
            session_id=sid,
            user_message=user_msg,
            assistant_answer=assistant_ans,
        )

    if wait:
        outcome = await worker.execute_now(
            approval.id,
            graph=_graph(request),
            coordination=coordination,
            session_factory=_session_factory(request),
            memory_scheduler=_schedule_memory,
        )
        if outcome.get("execution_status") == "failed":
            raise HTTPException(502, detail=f"Approval retry failed: {outcome.get('error')}")
        session.expire_all()
        refreshed = await session.get(ApprovalRequest, approval_id)
        assert refreshed is not None
        users = await _users_for_approvals(session, [refreshed])
        return _build_decision_response(
            _approval_dict(refreshed, users),
            session_id=refreshed.session_id,
            execution_status=refreshed.execution_status,
            message_id=outcome.get("message_id"),
            state=outcome.get("state"),
        )

    worker.enqueue(
        approval.id,
        graph=_graph(request),
        coordination=coordination,
        session_factory=_session_factory(request),
        memory_scheduler=_schedule_memory,
    )
    users = await _users_for_approvals(session, [approval])
    return _build_decision_response(
        _approval_dict(approval, users),
        session_id=approval.session_id,
        execution_status="queued",
    )


@router.get("/approvals/{approval_id}/events")
async def stream_approval_events(
    approval_id: int,
    request: Request,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """SSE stream delivering real-time approval decision and async resume progress to advisor/compliance UI."""
    approval = await session.get(ApprovalRequest, approval_id)
    if approval is None:
        raise HTTPException(404, detail="Approval not found")
    if not _can_view(approval, user):
        raise HTTPException(403, detail="Approval access denied")

    session_factory = session_factory_from(session)
    await session.close()
    coordination = _coordination(request)
    channel = approval_event_channel(approval_id)

    async def snapshot():
        async with session_factory() as snapshot_session:
            row = await snapshot_session.get(ApprovalRequest, approval_id)
            return _approval_snapshot(row) | {"event": "snapshot"} if row is not None else None

    async def event_generator():
        async with coordination.subscribe_events(channel) as stream:
            initial = await snapshot()
            if initial is None:
                return
            yield {"event": "status", "data": json.dumps(initial, ensure_ascii=False)}
            terminal = {"completed", "failed"}
            if initial["execution_status"] in terminal:
                return
            async with aclosing(with_heartbeats(stream, SSE_HEARTBEAT_SECONDS)) as events:
                async for payload in events:
                    if await request.is_disconnected():
                        return
                    if payload is None:
                        payload = await snapshot()
                        if payload is None:
                            return
                        if payload["execution_status"] not in terminal:
                            yield {"event": "ping", "data": json.dumps({"approval_id": approval_id})}
                            continue
                    yield {"event": "status", "data": json.dumps(payload, ensure_ascii=False)}
                    if payload.get("execution_status") in terminal:
                        return

    return EventSourceResponse(event_generator())


@router.get("/risk-tickets", response_model=list[RiskAlertTicketOut])
async def list_risk_tickets(
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    query = select(RiskAlertTicket)
    if user.role == "advisor":
        visible = [RiskAlertTicket.created_by_user_id == user.id]
        if user.allowed_client_ids:
            visible.append(RiskAlertTicket.client_id.in_(user.allowed_client_ids))
        query = query.where(or_(*visible))
    elif user.role not in {"compliance", "admin"}:
        raise HTTPException(403, detail="Risk ticket access denied")
    return list((await session.execute(
        query.order_by(RiskAlertTicket.created_at.desc(), RiskAlertTicket.id.desc())
    )).scalars())
