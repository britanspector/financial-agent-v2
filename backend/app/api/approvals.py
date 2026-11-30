"""Human approval and persisted risk-ticket endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graph import FinancialAgentGraph
from app.api.chat import _schedule_memory_extraction
from app.api.deps import current_user
from app.core.rbac import PolicyDecision, authorize
from app.db.models import AppUser, ApprovalRequest, ChatMessage, RiskAlertTicket
from app.db.session import get_session
from app.schemas import ApprovalDecisionIn, ApprovalDecisionResponse, ApprovalOut, RiskAlertTicketOut
from app.services.audit import AuditService

router = APIRouter(prefix="/api", tags=["approvals"])


def _graph(request: Request) -> FinancialAgentGraph:
    graph = getattr(request.app.state, "agent_graph", None)
    if graph is None:
        raise RuntimeError("agent graph is not initialized")
    return graph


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
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    policy = authorize(user.role, "approve:requests", allowed_client_ids=user.allowed_client_ids)
    if policy.decision != PolicyDecision.ALLOW:
        raise HTTPException(403, detail={"policy_decision": policy.decision.value, "reason": policy.reason})

    approval = await session.get(ApprovalRequest, approval_id)
    if approval is None:
        raise HTTPException(404, detail="Approval not found")
    if approval.status != "pending":
        raise HTTPException(409, detail="Approval already decided")
    if not approval.thread_id:
        raise HTTPException(409, detail="Approval has no resumable graph thread")

    approval.status = payload.decision
    approval.approver_id = user.id
    approval.decision_note = payload.decision_note
    approval.decided_at = datetime.now(timezone.utc)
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
        },
    )
    await session.commit()
    await session.refresh(approval)

    requester = await session.get(AppUser, approval.requester_id)
    if requester is None:
        raise HTTPException(409, detail="Approval requester no longer exists")
    state = await _graph(request).resume(
        approval.thread_id,
        {
            "decision": payload.decision,
            "approval_id": approval.id,
            "decision_note": payload.decision_note,
            "edited_arguments": payload.edited_arguments,
        },
        user=requester,
        session=session,
    )
    if state.get("interrupted"):
        raise HTTPException(409, detail="Graph remained interrupted after approval decision")

    pending_message: ChatMessage | None = None
    if approval.session_id is not None:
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
        metadata["approval"] = {**metadata.get("approval", {}), "status": payload.decision}
        pending_message.metadata_json = metadata

    final_message: ChatMessage | None = None
    if approval.session_id is not None:
        final_message = ChatMessage(
            session_id=approval.session_id,
            role="assistant",
            content=state.get("answer", ""),
            metadata_json={
                "status": "completed",
                "evidence": state.get("evidence_map", {}),
                "trace": state.get("trace", []),
                "usage": state.get("usage", {}),
                "guard_flags": state.get("guard_flags", []),
                "llm_calls": state.get("llm_calls", []),
                "context_metrics": state.get("context_metrics", {}),
                "trace_edges": state.get("trace_edges", []),
                "approval_id": approval.id,
                "approval_decision": payload.decision,
            },
        )
        session.add(final_message)
    await session.commit()
    if final_message is not None:
        await session.refresh(final_message)
        _schedule_memory_extraction(
            request,
            user_id=requester.id,
            session_id=approval.session_id,
            user_message=state.get("message", ""),
            assistant_answer=final_message.content,
        )

    users = await _users_for_approvals(session, [approval])
    return {
        "approval": _approval_dict(approval, users),
        "session_id": approval.session_id,
        "message_id": final_message.id if final_message else None,
        "answer": state.get("answer", ""),
        "evidence": state.get("evidence_map", {}),
        "trace": state.get("trace", []),
        "usage": state.get("usage", {}),
        "guard_flags": state.get("guard_flags", []),
        "llm_calls": state.get("llm_calls", []),
        "context_metrics": state.get("context_metrics", {}),
        "trace_edges": state.get("trace_edges", []),
    }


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
