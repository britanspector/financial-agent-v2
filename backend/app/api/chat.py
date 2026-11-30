"""Authenticated JSON and SSE chat transports over the same graph runtime."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.agent.graph import FinancialAgentGraph
from app.agent.memory_store import extract_and_store_memories
from app.api.deps import current_user
from app.core.config import settings
from app.db.models import AppUser, ChatMessage, ChatSession
from app.db.session import AsyncSessionLocal, get_session
from app.schemas import ChatRequest, ChatResponse

router = APIRouter(prefix="/api/chat", tags=["chat"])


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


async def _save_assistant(session: AsyncSession, session_id: int, state: dict[str, Any]) -> ChatMessage:
    interrupted = bool(state.get("interrupted"))
    approval = state.get("interrupt_payload", {}) if interrupted else {}
    approval = approval if isinstance(approval, dict) else {}
    approval_id = approval.get("approval_id")
    metadata = {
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
    content = state.get("answer", "")
    if interrupted:
        content = f"该请求涉及受控操作，已提交合规审批（审批单 #{approval_id}），等待审批后将自动继续执行。"
    row = ChatMessage(
        session_id=session_id,
        role="assistant",
        content=content,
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
    state = await _graph(request).run(
        payload.message,
        session_id=chat_session.id,
        user=user,
        session=session,
        retrieval_mode=payload.retrieval_mode,
        thread_id=thread_id,
    )
    assistant = await _save_assistant(session, chat_session.id, state)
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

    async def events():
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

        async def token_callback(delta: str) -> None:
            await queue.put(("token", {"delta": delta}))

        async def event_callback(event: str, node: str, data: dict[str, Any]) -> None:
            await queue.put((event, {"node": node, **data}))

        async def execute() -> None:
            try:
                state = await graph.run(
                    payload.message,
                    session_id=chat_session.id,
                    user=user,
                    session=session,
                    retrieval_mode=payload.retrieval_mode,
                    thread_id=thread_id,
                    token_callback=token_callback,
                    event_callback=event_callback,
                )
                assistant = await _save_assistant(session, chat_session.id, state)
                if state.get("interrupted"):
                    interrupt_payload = state.get("interrupt_payload", {})
                    await queue.put(("approval_required", {
                        **interrupt_payload,
                        "approval_id": interrupt_payload.get("approval_id"),
                        "message_id": assistant.id,
                    }))
                    await queue.put(("done", {
                        "session_id": chat_session.id,
                        "message_id": assistant.id,
                        "answer": assistant.content,
                        "evidence": state.get("evidence_map", {}),
                        "trace": state.get("trace", []),
                        "usage": state.get("usage", {}),
                        "guard_flags": state.get("guard_flags", []),
                        "llm_calls": state.get("llm_calls", []),
                        "context_metrics": state.get("context_metrics", {}),
                        "trace_edges": state.get("trace_edges", []),
                        "status": "pending_approval",
                    }))
                    return
                _schedule_memory_extraction(
                    request,
                    user_id=user.id,
                    session_id=chat_session.id,
                    user_message=payload.message,
                    assistant_answer=assistant.content,
                )
                await queue.put(("evidence", {"evidence": state.get("evidence_map", {})}))
                await queue.put(("done", {
                    "session_id": chat_session.id,
                    "message_id": assistant.id,
                    "answer": state.get("answer", ""),
                    "usage": state.get("usage", {}),
                    "guard_flags": state.get("guard_flags", []),
                    "evidence": state.get("evidence_map", {}),
                    "trace": state.get("trace", []),
                    "llm_calls": state.get("llm_calls", []),
                    "context_metrics": state.get("context_metrics", {}),
                    "trace_edges": state.get("trace_edges", []),
                    "status": "completed",
                }))
            except Exception as exc:
                await session.rollback()
                msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                await queue.put(("error", {"message": msg}))

        yield {"event": "session_info", "data": json.dumps({"session_id": chat_session.id}, ensure_ascii=False)}
        task = asyncio.create_task(execute())
        try:
            while True:
                event, data = await queue.get()
                yield {"event": event, "data": json.dumps(data, ensure_ascii=False, default=str)}
                if event in {"done", "error"}:
                    break
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return EventSourceResponse(events())
