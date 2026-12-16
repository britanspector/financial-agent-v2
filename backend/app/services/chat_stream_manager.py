"""Decoupled background chat stream manager with Redis event replay (Last-Event-ID) and graceful stop persistence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.graph import FinancialAgentGraph
from app.core.redis_client import CoordinationStore, CoordinationUnavailableError
from app.db.models import AppUser, ChatMessage
from app.services.observability import TraceCollector
from app.services.online_eval_service import OnlineRedEvalService
from app.services.policy_service import PolicyService
from app.services.sse import with_heartbeats

MemoryScheduler = Callable[[int, int, str, str], None]

STREAM_TTL_SECONDS = 600
SSE_HEARTBEAT_SECONDS = 15.0
STOP_POLL_SECONDS = 1.0


def _stream_key(run_id: str) -> str:
    return f"chat:stream:events:{run_id}"


def _notify_channel(run_id: str) -> str:
    return f"chat:stream:notify:{run_id}"


def _meta_key(run_id: str) -> str:
    return f"chat:stream:meta:{run_id}"


def _stop_key(run_id: str) -> str:
    return f"chat:stream:stop:{run_id}"


def _session_active_key(session_id: int) -> str:
    return f"chat:stream:active:{session_id}"


@dataclass
class _RunHandle:
    run_id: str
    session_id: int
    user_id: int
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    finalizing: bool = False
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
        policy_service: PolicyService | None = None,
        online_eval_service: OnlineRedEvalService | None = None,
    ) -> str:
        run_id = uuid4().hex[:16]
        handle = _RunHandle(run_id=run_id, session_id=session_id, user_id=user.id)

        meta = {
            "run_id": run_id,
            "session_id": session_id,
            "user_id": user.id,
            "status": "running",
        }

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
        await coordination.set_stream_meta(_meta_key(run_id), meta, ttl_seconds=STREAM_TTL_SECONDS, require_redis=True)
        await coordination.set_stream_meta(_session_active_key(session_id), meta, ttl_seconds=STREAM_TTL_SECONDS, require_redis=True)

        async def _execute() -> None:
            owner = asyncio.current_task()
            assert owner is not None

            async def watch_for_stop() -> None:
                async with coordination.subscribe_events(_stop_key(run_id)) as stream:
                    async with aclosing(with_heartbeats(stream, STOP_POLL_SECONDS)) as events:
                        async for _ in events:
                            if handle.finalizing:
                                return
                            try:
                                stopped = await coordination.get_stream_meta(_stop_key(run_id), require_redis=True)
                            except CoordinationUnavailableError:
                                continue
                            if stopped and not handle.finalizing:
                                handle.stop_event.set()
                                owner.cancel()
                                return

            watcher = asyncio.create_task(watch_for_stop())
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
            final_persisted = False
            collector = TraceCollector(
                "chat_stream", "financial_agent.run", user=user, session_id=session_id,
                thread_id=thread_id, input_preview=message, metadata={"stream_run_id": run_id},
                capture_payloads=False,
            )
            saved_id: int | None = None
            try:
                if handle.stop_event.is_set() or await coordination.get_stream_meta(_stop_key(run_id), require_redis=True):
                    raise asyncio.CancelledError()
                async with session_factory() as run_session:
                    await collector.load_capture_policy(
                        run_session, policy_service or getattr(graph, "policy_service", None),
                    )
                    with collector.activate():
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
                    collector.apply_state(state)
                    state["trace_id"] = collector.trace_id
                    remote_stop = await coordination.get_stream_meta(_stop_key(run_id), require_redis=True)
                    if remote_stop or handle.stop_event.is_set():
                        raise asyncio.CancelledError()
                    handle.finalizing = True
                    persist = asyncio.create_task(_save_assistant_message(run_session, session_id, state))
                    try:
                        assistant = await asyncio.shield(persist)
                    except asyncio.CancelledError:
                        assistant = await persist
                    final_persisted = True
                    saved_id = assistant.id
                    final_status = collector.status
                    await collector.persist(session_factory, message_id=saved_id)
                    if online_eval_service is not None and policy_service is not None and final_status == "completed":
                        await online_eval_service.maybe_schedule(
                            collector.trace_id, session_factory=session_factory, policy_service=policy_service,
                            llm=getattr(graph, "llm", None),
                        )
                    if state.get("interrupted"):
                        interrupt_payload = state.get("interrupt_payload", {})
                        await _emit("approval_required", {
                            **interrupt_payload,
                            "trace_id": collector.trace_id,
                            "message_id": assistant.id,
                            "answer": assistant.content,
                            "evidence": state.get("evidence_map", {}),
                        })
                        await _emit("done", {
                            "trace_id": collector.trace_id,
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
                            "trace_id": collector.trace_id,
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
                if final_persisted:
                    return
                final_status = "stopped_by_user"
                partial_text = "".join(handle.partial_tokens).strip()
                content = partial_text or "（已按用户请求停止生成）"
                try:
                    async with session_factory() as stop_session:
                        row = ChatMessage(
                            session_id=session_id,
                            role="assistant",
                            content=content,
                            metadata_json={
                                "trace_id": collector.trace_id,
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
                collector.status = final_status
                collector.output_preview = content
                await collector.persist(session_factory, message_id=saved_id)
                await _emit("done", {
                    "trace_id": collector.trace_id,
                    "run_id": run_id,
                    "session_id": session_id,
                    "message_id": saved_id,
                    "answer": content,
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
                if not final_persisted:
                    collector.fail(exc)
                    collector.output_preview = "".join(handle.partial_tokens)
                    await collector.persist(session_factory, message_id=saved_id)
                msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                try:
                    await _emit("error", {"run_id": run_id, "message": msg, "trace_id": collector.trace_id})
                except CoordinationUnavailableError:
                    pass
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                self._handles.pop(run_id, None)
                done_meta = {
                    "run_id": run_id,
                    "session_id": session_id,
                    "user_id": user.id,
                    "status": final_status,
                }
                try:
                    await coordination.set_stream_meta(_meta_key(run_id), done_meta, ttl_seconds=STREAM_TTL_SECONDS, require_redis=True)
                    active_meta = await coordination.get_stream_meta(_session_active_key(session_id), require_redis=True)
                    if active_meta and active_meta.get("run_id") == run_id:
                        await coordination.set_stream_meta(_session_active_key(session_id), done_meta, ttl_seconds=60, require_redis=True)
                except CoordinationUnavailableError:
                    pass

        self._handles[run_id] = handle
        handle.task = asyncio.create_task(_execute(), name=f"chat-stream-{run_id}")
        return run_id

    async def stop_run(
        self,
        run_id: str,
        *,
        user_id: int,
        coordination: CoordinationStore,
    ) -> dict[str, Any]:
        meta = await coordination.get_stream_meta(_meta_key(run_id), require_redis=True)
        if meta is None:
            return {"found": False}
        if int(meta.get("user_id", -1)) != user_id:
            return {"forbidden": True}
        handle = self._handles.get(run_id)
        status = meta.get("status", "completed")
        if status != "running" or (handle is not None and handle.finalizing):
            return {"found": True, "stopped": False, "status": status}

        # Persist first so a stop is observed even if pub/sub misses a notification.
        await coordination.set_stream_meta(
            _stop_key(run_id), {"stopped": True}, ttl_seconds=STREAM_TTL_SECONDS, require_redis=True,
        )
        await coordination.publish_event(_stop_key(run_id), {"stopped": True})
        if handle is not None and handle.task is not None:
            await asyncio.shield(handle.task)
            latest = await self.get_run_meta(run_id, coordination=coordination)
            status = latest["status"] if latest else "stopping"
            return {"found": True, "stopped": status == "stopped_by_user", "status": status}
        return {"found": True, "stopped": True, "status": "stopping"}

    async def get_run_meta(self, run_id: str, *, coordination: CoordinationStore) -> dict[str, Any] | None:
        return await coordination.get_stream_meta(_meta_key(run_id), require_redis=True)

    async def get_active_session_run(
        self,
        session_id: int,
        *,
        user_id: int,
        coordination: CoordinationStore,
    ) -> dict[str, Any] | None:
        meta = await coordination.get_stream_meta(_session_active_key(session_id), require_redis=True)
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
            meta = await coordination.get_stream_meta(_meta_key(run_id), require_redis=True)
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
            async with aclosing(with_heartbeats(live_stream, SSE_HEARTBEAT_SECONDS)) as events:
                async for item in events:
                    if is_disconnected is not None and await is_disconnected():
                        return
                    if item is None:
                        catchup = await coordination.read_stream_events(_stream_key(run_id), after_id=last_sent)
                        for missed in catchup:
                            last_sent = int(missed["id"])
                            yield missed
                            if missed.get("event") in {"done", "error"}:
                                return
                        meta = await self.get_run_meta(run_id, coordination=coordination)
                        if meta is not None and meta.get("status") != "running":
                            return
                        yield {"id": last_sent, "event": "ping", "data": {"run_id": run_id}}
                        continue

                    eid = int(item.get("id", 0) or 0)
                    if eid <= last_sent:
                        continue
                    last_sent = eid
                    yield item
                    if item.get("event") in {"done", "error"}:
                        return

    async def shutdown(self) -> None:
        tasks = [h.task for h in self._handles.values() if h.task is not None and not h.task.done()]
        for handle in self._handles.values():
            if not handle.finalizing and handle.task is not None and not handle.task.done():
                handle.stop_event.set()
                handle.task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._handles.clear()


async def _save_assistant_message(session: AsyncSession, session_id: int, state: dict[str, Any]) -> ChatMessage:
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
