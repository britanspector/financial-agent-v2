"""Decoupled background chat stream manager with Redis event replay (Last-Event-ID) and graceful stop persistence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.graph import FinancialAgentGraph
from app.core.redis_client import CoordinationStore
from app.db.models import AppUser, ChatMessage

MemoryScheduler = Callable[[int, int, str, str], None]

STREAM_TTL_SECONDS = 600


def _stream_key(run_id: str) -> str:
    return f"chat:stream:events:{run_id}"


def _notify_channel(run_id: str) -> str:
    return f"chat:stream:notify:{run_id}"


def _meta_key(run_id: str) -> str:
    return f"chat:stream:meta:{run_id}"


def _session_active_key(session_id: int) -> str:
    return f"chat:stream:active:{session_id}"


@dataclass
class _RunHandle:
    run_id: str
    session_id: int
    user_id: int
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    partial_tokens: list[str] = field(default_factory=list)
    live_trace: list[dict[str, Any]] = field(default_factory=list)


class ChatStreamManager:
    """Owns chat generation tasks independently of HTTP connections so refreshes reconnect and stops save partial text."""

    def __init__(self) -> None:
        self._handles: dict[str, _RunHandle] = {}

    async def start_run(
        self,
        *,
        session_id: int,
        user: AppUser,
        message: str,
        retrieval_mode: str,
        thread_id: str,
        graph: FinancialAgentGraph,
        coordination: CoordinationStore,
        session_factory: async_sessionmaker[AsyncSession],
        memory_scheduler: MemoryScheduler | None = None,
    ) -> str:
        run_id = uuid4().hex[:16]
        handle = _RunHandle(run_id=run_id, session_id=session_id, user_id=user.id)
        self._handles[run_id] = handle

        meta = {
            "run_id": run_id,
            "session_id": session_id,
            "user_id": user.id,
            "status": "running",
        }
        await coordination.set_stream_meta(_meta_key(run_id), meta, ttl_seconds=STREAM_TTL_SECONDS)
        await coordination.set_stream_meta(_session_active_key(session_id), meta, ttl_seconds=STREAM_TTL_SECONDS)

        async def _emit(event: str, data: dict[str, Any]) -> int:
            event_id = await coordination.append_stream_event(
                _stream_key(run_id),
                {"event": event, "data": data},
                ttl_seconds=STREAM_TTL_SECONDS,
            )
            await coordination.publish_event(
                _notify_channel(run_id),
                {"id": event_id, "event": event, "data": data},
            )
            return event_id

        await _emit("session_info", {"session_id": session_id, "run_id": run_id})

        async def _execute() -> None:
            async def token_callback(delta: str) -> None:
                if handle.stop_event.is_set():
                    raise asyncio.CancelledError()
                handle.partial_tokens.append(delta)
                await _emit("token", {"delta": delta})

            async def event_callback(event: str, node: str, data: dict[str, Any]) -> None:
                if handle.stop_event.is_set():
                    raise asyncio.CancelledError()
                if event == "node_end":
                    handle.live_trace.append({"node": node, **data})
                await _emit(event, {"node": node, **data})

            final_status = "completed"
            try:
                async with session_factory() as run_session:
                    state = await graph.run(
                        message,
                        session_id=session_id,
                        user=user,
                        session=run_session,
                        retrieval_mode=retrieval_mode,  # type: ignore[arg-type]
                        thread_id=thread_id,
                        token_callback=token_callback,
                        event_callback=event_callback,
                    )
                    assistant = await _save_assistant_message(run_session, session_id, state)
                    if state.get("interrupted"):
                        final_status = "pending_approval"
                        interrupt_payload = state.get("interrupt_payload", {})
                        await _emit("approval_required", {
                            **interrupt_payload,
                            "approval_id": interrupt_payload.get("approval_id"),
                            "message_id": assistant.id,
                        })
                        await _emit("done", {
                            "run_id": run_id,
                            "session_id": session_id,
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
                        })
                    else:
                        if memory_scheduler is not None:
                            memory_scheduler(user.id, session_id, message, assistant.content)
                        await _emit("evidence", {"evidence": state.get("evidence_map", {})})
                        await _emit("done", {
                            "run_id": run_id,
                            "session_id": session_id,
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
                        })
            except asyncio.CancelledError:
                final_status = "stopped_by_user"
                partial_text = "".join(handle.partial_tokens).strip()
                saved_id: int | None = None
                try:
                    async with session_factory() as stop_session:
                        content = partial_text or "（已按用户请求停止生成）"
                        row = ChatMessage(
                            session_id=session_id,
                            role="assistant",
                            content=content,
                            metadata_json={
                                "status": "stopped_by_user",
                                "stopped_by_user": True,
                                "evidence": {},
                                "trace": handle.live_trace,
                                "usage": {},
                                "guard_flags": [],
                                "llm_calls": [],
                                "context_metrics": {},
                                "trace_edges": [],
                            },
                        )
                        stop_session.add(row)
                        await stop_session.commit()
                        await stop_session.refresh(row)
                        saved_id = row.id
                except Exception:
                    saved_id = None
                await _emit("done", {
                    "run_id": run_id,
                    "session_id": session_id,
                    "message_id": saved_id,
                    "answer": partial_text or "（已按用户请求停止生成）",
                    "evidence": {},
                    "trace": handle.live_trace,
                    "usage": {},
                    "guard_flags": [],
                    "llm_calls": [],
                    "context_metrics": {},
                    "trace_edges": [],
                    "status": "stopped_by_user",
                })
            except Exception as exc:
                final_status = "error"
                msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                await _emit("error", {"run_id": run_id, "message": msg})
            finally:
                done_meta = {
                    "run_id": run_id,
                    "session_id": session_id,
                    "user_id": user.id,
                    "status": final_status,
                }
                await coordination.set_stream_meta(_meta_key(run_id), done_meta, ttl_seconds=STREAM_TTL_SECONDS)
                active_meta = await coordination.get_stream_meta(_session_active_key(session_id))
                if active_meta and active_meta.get("run_id") == run_id:
                    await coordination.set_stream_meta(_session_active_key(session_id), done_meta, ttl_seconds=60)
                self._handles.pop(run_id, None)

        handle.task = asyncio.create_task(_execute(), name=f"chat-stream-{run_id}")
        return run_id

    async def stop_run(
        self,
        run_id: str,
        *,
        user_id: int,
        coordination: CoordinationStore,
    ) -> dict[str, Any]:
        meta = await coordination.get_stream_meta(_meta_key(run_id))
        if meta is None:
            return {"found": False}
        if int(meta.get("user_id", -1)) != user_id:
            return {"forbidden": True}
        handle = self._handles.get(run_id)
        if handle is not None and handle.task is not None and not handle.task.done():
            handle.stop_event.set()
            handle.task.cancel()
            await asyncio.gather(handle.task, return_exceptions=True)
            return {"found": True, "stopped": True, "status": "stopped_by_user"}
        return {"found": True, "stopped": False, "status": meta.get("status", "completed")}

    async def get_run_meta(self, run_id: str, *, coordination: CoordinationStore) -> dict[str, Any] | None:
        return await coordination.get_stream_meta(_meta_key(run_id))

    async def get_active_session_run(
        self,
        session_id: int,
        *,
        user_id: int,
        coordination: CoordinationStore,
    ) -> dict[str, Any] | None:
        meta = await coordination.get_stream_meta(_session_active_key(session_id))
        if meta is None or int(meta.get("user_id", -1)) != user_id:
            return None
        if meta.get("status") != "running":
            return None
        return meta

    async def iter_events(
        self,
        run_id: str,
        *,
        coordination: CoordinationStore,
        after_id: int = 0,
        is_disconnected: Callable[[], Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Replay missed buffered events (> after_id), then tail live events without duplicates until terminal."""
        last_sent = max(0, after_id)

        async with coordination.subscribe_events(_notify_channel(run_id)) as live_stream:
            # Step 1: Replay everything already buffered since after_id.
            buffered = await coordination.read_stream_events(_stream_key(run_id), after_id=last_sent)
            for item in buffered:
                eid = int(item["id"])
                if eid <= last_sent:
                    continue
                last_sent = eid
                yield item
                if item.get("event") in {"done", "error"}:
                    return

            # If the run already finished before subscribing, exit cleanly.
            meta = await coordination.get_stream_meta(_meta_key(run_id))
            if meta is not None and meta.get("status") != "running":
                tail = await coordination.read_stream_events(_stream_key(run_id), after_id=last_sent)
                for item in tail:
                    eid = int(item["id"])
                    if eid <= last_sent:
                        continue
                    last_sent = eid
                    yield item
                return

            # Step 2: Tail live events with strict watermark deduplication.
            iterator = live_stream.__aiter__()
            while True:
                if is_disconnected is not None and await is_disconnected():
                    return
                try:
                    item = await asyncio.wait_for(iterator.__anext__(), timeout=15.0)
                except asyncio.TimeoutError:
                    # Catch up from buffer in case a notification was missed.
                    catchup = await coordination.read_stream_events(_stream_key(run_id), after_id=last_sent)
                    for missed in catchup:
                        eid = int(missed["id"])
                        if eid <= last_sent:
                            continue
                        last_sent = eid
                        yield missed
                        if missed.get("event") in {"done", "error"}:
                            return
                    meta = await coordination.get_stream_meta(_meta_key(run_id))
                    if meta is not None and meta.get("status") != "running":
                        return
                    yield {"id": last_sent, "event": "ping", "data": {"run_id": run_id}}
                    continue
                except StopAsyncIteration:
                    return

                eid = int(item.get("id", 0) or 0)
                if eid <= last_sent:
                    continue
                last_sent = eid
                yield item
                if item.get("event") in {"done", "error"}:
                    return

    async def shutdown(self) -> None:
        tasks = [h.task for h in self._handles.values() if h.task is not None and not h.task.done()]
        for h in self._handles.values():
            h.stop_event.set()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._handles.clear()


async def _save_assistant_message(session: AsyncSession, session_id: int, state: dict[str, Any]) -> ChatMessage:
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
