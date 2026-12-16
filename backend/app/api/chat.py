"""Authenticated JSON and SSE chat transports over the same graph runtime."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.agent.graph import FinancialAgentGraph
from app.agent.memory_store import extract_and_store_memories
from app.api.deps import current_user
from app.core.config import settings
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import AppUser, ChatMessage, ChatSession, TraceScore
from app.db.session import AsyncSessionLocal, get_session, session_factory_from
from app.schemas import ChatRequest, ChatResponse, MessageFeedbackRequest, TraceScoreOut
from app.services.chat_stream_manager import ChatStreamManager
from app.services.observability import TraceCollector

router = APIRouter(prefix="/api/chat", tags=["chat"])


@router.post("/messages/{message_id}/feedback", response_model=TraceScoreOut)
async def submit_message_feedback(
    message_id: int, payload: MessageFeedbackRequest, user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if session.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE, so acquire its writer lock before reading existing feedback.
        await session.execute(update(ChatMessage).where(ChatMessage.id == message_id).values(id=ChatMessage.id))
    message = await session.scalar(select(ChatMessage).where(ChatMessage.id == message_id).with_for_update())
    if message is None:
        raise HTTPException(404, "Message not found")
    if message.role != "assistant":
        raise HTTPException(422, "Feedback requires an assistant message")
    if user.role != "admin":
        owner_id = await session.scalar(select(ChatSession.user_id).where(ChatSession.id == message.session_id))
        if owner_id != user.id:
            raise HTTPException(403, "Message belongs to another user")

    score = await session.scalar(select(TraceScore).where(
        TraceScore.name == "user_feedback", TraceScore.source == "user", TraceScore.message_id == message.id,
        TraceScore.created_by_user_id == user.id,
    ))
    metadata = message.metadata_json or {}
    if score is None:
        score = TraceScore(
            message_id=message.id, name="user_feedback", source="user", created_by_user_id=user.id,
        )
        session.add(score)
    score.trace_id = metadata.get("trace_id")
    score.created_by_username = user.username
    score.value = 1.0 if payload.rating == "thumbs_up" else 0.0
    score.string_value = payload.rating
    score.comment = payload.comment
    message.metadata_json = {
        **metadata, "feedback": {
            "rating": payload.rating, "comment": payload.comment, "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    await session.commit()
    return score


async def _session_for_request(
    payload: ChatRequest,
    user: AppUser,
    session: AsyncSession,
) -> ChatSession:
    if payload.session_id is None:
        title = payload.message.strip().replace("\n", " ")[:30] or "New session"
        row = ChatSession(user_id=user.id, title=title)
        session.add(row)
        await session.flush()
        return row
    row = (await session.execute(
        select(ChatSession).where(ChatSession.id == payload.session_id, ChatSession.user_id == user.id)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, detail="Session not found")
    return row


async def _prepare(
    payload: ChatRequest,
    user: AppUser,
    session: AsyncSession,
) -> tuple[ChatSession, ChatMessage]:
    chat_session = await _session_for_request(payload, user, session)
    message = ChatMessage(session_id=chat_session.id, role="user", content=payload.message, metadata_json={})
    chat_session.updated_at = datetime.now(timezone.utc)
    session.add(message)
    await session.commit()
    await session.refresh(chat_session)
    await session.refresh(message)
    return chat_session, message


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


def _stream_manager(request: Request) -> ChatStreamManager:
    manager = getattr(request.app.state, "chat_stream_manager", None)
    if manager is None:
        manager = ChatStreamManager()
        request.app.state.chat_stream_manager = manager
    return manager


async def _save_assistant(session: AsyncSession, session_id: int, state: dict[str, Any]) -> ChatMessage:
    interrupted = bool(state.get("interrupted"))
    approval = state.get("interrupt_payload", {}) if interrupted else {}
    approval = approval if isinstance(approval, dict) else {}
    approval_id = approval.get("approval_id")
    metadata = {
        "trace_id": state.get("trace_id"),
        "evidence": state.get("evidence_map", {}),
        "trace": state.get("trace", []),
        "usage": state.get("usage", {}),
        "guard_flags": state.get("guard_flags", []),
        "llm_calls": state.get("llm_calls", []),
        "context_metrics": state.get("context_metrics", {}),
        "trace_edges": state.get("trace_edges", []),
        "status": "pending_approval" if interrupted else "completed",
    }
    if interrupted:
        metadata.update(approval_id=approval_id, approval={**approval, "status": "pending"})
    row = ChatMessage(
        session_id=session_id,
        role="assistant",
        content=state.get("answer", ""),
        metadata_json=metadata,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


def _schedule_memory_extraction(
    request: Request,
    *,
    user_id: int,
    session_id: int,
    user_message: str,
    assistant_answer: str,
) -> None:
    custom_extractor = getattr(request.app.state, "memory_extractor", None)
    configured_key = settings.qwen_api_key.get_secret_value() if settings.qwen_api_key else ""
    if not settings.memory_auto_extract_enabled or (not configured_key and custom_extractor is None):
        return
    graph = _graph(request)
    extractor = custom_extractor or extract_and_store_memories
    session_factory = getattr(request.app.state, "memory_session_factory", AsyncSessionLocal)

    async def run() -> None:
        try:
            await extractor(
                getattr(graph, "llm", None),
                session_factory,
                user_id=user_id,
                session_id=session_id,
                user_message=user_message,
                assistant_answer=assistant_answer,
            )
        except Exception:
            # Custom test/application extractors receive the same never-fail guarantee.
            return

    task = asyncio.create_task(run())
    tasks = getattr(request.app.state, "memory_background_tasks", None)
    if tasks is None:
        tasks = set()
        request.app.state.memory_background_tasks = tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)


@router.post("", response_model=ChatResponse)
async def chat(
    payload: ChatRequest,
    request: Request,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    chat_session, user_message = await _prepare(payload, user, session)
    thread_id = f"session-{chat_session.id}-turn-{user_message.id}"
    factory = session_factory_from(session)
    graph = _graph(request)
    collector = await TraceCollector.start(
        "chat", "financial_agent.run", session=session, policy_service=getattr(request.app.state, "policy_service", None),
        user=user, input_preview=payload.message, session_id=chat_session.id, thread_id=thread_id,
    )
    try:
        with collector.activate():
            state = await graph.run(
                payload.message,
                session_id=chat_session.id,
                user=user,
                session=session,
                retrieval_mode=payload.retrieval_mode,
                thread_id=thread_id,
            )
        collector.apply_state(state)
        state["trace_id"] = collector.trace_id
        assistant = await _save_assistant(session, chat_session.id, state)
    except Exception as exc:
        collector.fail(exc)
        await session.rollback()
        await collector.persist(factory)
        raise
    await collector.persist(factory, message_id=assistant.id)
    online_eval = getattr(request.app.state, "online_eval_service", None)
    if online_eval is not None and collector.status == "completed":
        await online_eval.maybe_schedule(
            collector.trace_id, session_factory=factory, policy_service=request.app.state.policy_service,
            llm=getattr(graph, "llm", None),
        )
    if not state.get("interrupted"):
        _schedule_memory_extraction(
            request,
            user_id=user.id,
            session_id=chat_session.id,
            user_message=payload.message,
            assistant_answer=assistant.content,
        )
    return ChatResponse(
        session_id=chat_session.id,
        message_id=assistant.id,
        trace_id=collector.trace_id,
        answer=assistant.content,
        evidence=state.get("evidence_map", {}),
        trace=state.get("trace", []),
        usage=state.get("usage", {}),
        guard_flags=state.get("guard_flags", []),
        llm_calls=state.get("llm_calls", []),
        context_metrics=state.get("context_metrics", {}),
        trace_edges=state.get("trace_edges", []),
        status="pending_approval" if state.get("interrupted") else "completed",
        pending_approval=state.get("interrupt_payload") if state.get("interrupted") else None,
    )


@router.post("/stream")
async def chat_stream(
    payload: ChatRequest,
    request: Request,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    chat_session, user_message = await _prepare(payload, user, session)
    thread_id = f"session-{chat_session.id}-turn-{user_message.id}"
    graph = _graph(request)
    coordination = _coordination(request)
    manager = _stream_manager(request)

    def _schedule_memory(uid: int, sid: int, user_msg: str, assistant_ans: str) -> None:
        _schedule_memory_extraction(
            request,
            user_id=uid,
            session_id=sid,
            user_message=user_msg,
            assistant_answer=assistant_ans,
        )

    session_factory = session_factory_from(session)
    session_id = chat_session.id
    await session.close()
    try:
        run_id = await manager.start_run(
            session_id=session_id,
            user=user,
            message=payload.message,
            retrieval_mode=payload.retrieval_mode,
            thread_id=thread_id,
            graph=graph,
            coordination=coordination,
            session_factory=session_factory,
            memory_scheduler=_schedule_memory,
            online_eval_service=getattr(request.app.state, "online_eval_service", None),
            policy_service=getattr(request.app.state, "policy_service", None),
        )
    except CoordinationUnavailableError as exc:
        raise HTTPException(503, detail=str(exc)) from exc

    return EventSourceResponse(_chat_stream_events(request, manager, coordination, run_id))


@router.get("/runs/{run_id}/stream")
async def resume_chat_stream(
    run_id: str,
    request: Request,
    after_id: int = Query(default=0, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Reconnect to an active or recently finished chat stream from Last-Event-ID without losing tokens."""
    coordination = _coordination(request)
    manager = _stream_manager(request)
    try:
        meta = await manager.get_run_meta(run_id, coordination=coordination)
    except CoordinationUnavailableError as exc:
        raise HTTPException(503, detail=str(exc)) from exc
    if meta is None:
        raise HTTPException(404, detail="Chat stream run not found or expired")
    if int(meta.get("user_id", -1)) != user.id:
        raise HTTPException(403, detail="Not authorized to access this stream run")

    effective_after = after_id
    if last_event_id and last_event_id.strip().isdigit():
        effective_after = max(effective_after, int(last_event_id.strip()))

    await session.close()

    return EventSourceResponse(_chat_stream_events(request, manager, coordination, run_id, effective_after))


async def _chat_stream_events(
    request: Request,
    manager: ChatStreamManager,
    coordination: CoordinationStore,
    run_id: str,
    after_id: int = 0,
):
    try:
        async with aclosing(manager.iter_events(
            run_id,
            coordination=coordination,
            after_id=after_id,
            is_disconnected=request.is_disconnected,
        )) as events:
            async for item in events:
                yield {
                    "id": str(item["id"]),
                    "event": item["event"],
                    "data": json.dumps(item["data"], ensure_ascii=False, default=str),
                }
    except CoordinationUnavailableError:
        # A premature EOF lets the client reconnect from its last delivered ID.
        return


@router.post("/runs/{run_id}/stop")
async def stop_chat_stream(
    run_id: str,
    request: Request,
    user: AppUser = Depends(current_user),
):
    """Gracefully stop an active chat generation while preserving already-generated partial content in DB."""
    coordination = _coordination(request)
    manager = _stream_manager(request)
    try:
        result = await manager.stop_run(run_id, user_id=user.id, coordination=coordination)
    except CoordinationUnavailableError as exc:
        raise HTTPException(503, detail=str(exc)) from exc
    if result.get("forbidden"):
        raise HTTPException(403, detail="Not authorized to stop this stream run")
    if not result.get("found"):
        raise HTTPException(404, detail="Chat stream run not found")
    return result


@router.get("/sessions/{session_id}/active-run")
async def get_active_chat_run(
    session_id: int,
    request: Request,
    user: AppUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    """Allow frontend to detect and seamlessly reconnect to an in-flight stream after page refresh or tab switch."""
    owned = (await session.execute(
        select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user.id)
    )).scalar_one_or_none()
    if owned is None:
        raise HTTPException(404, detail="Session not found")
    try:
        meta = await _stream_manager(request).get_active_session_run(
            session_id,
            user_id=user.id,
            coordination=_coordination(request),
        )
    except CoordinationUnavailableError as exc:
        raise HTTPException(503, detail=str(exc)) from exc
    return {"active": meta is not None, "run": meta}
