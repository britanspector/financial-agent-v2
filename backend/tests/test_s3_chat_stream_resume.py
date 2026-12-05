import asyncio
import secrets
import json
import re
from contextlib import aclosing
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, Base
from app.db.session import get_session
from app.main import app
from app.services import chat_stream_manager as chat_manager_module
from app.services.chat_stream_manager import ChatStreamManager

ADVISOR_PASSWORD = secrets.token_urlsafe(12)


def _parse_sse(raw: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in re.split(r"\r?\n\r?\n", raw.strip()):
        if not block.strip():
            continue
        frame: dict[str, Any] = {"event": "message", "data": []}
        for line in block.splitlines():
            if not line or line.startswith(":"):
                continue
            if ":" in line:
                field, val = line.split(":", 1)
                val = val.lstrip(" ")
                if field == "id":
                    frame["id"] = int(val) if val.isdigit() else val
                elif field == "event":
                    frame["event"] = val
                elif field == "data":
                    frame["data"].append(val)
        if frame["data"]:
            frame["payload"] = json.loads("\n".join(frame["data"]))
            frames.append(frame)
    return frames


class MultiTokenGraph:
    async def run(
        self,
        message,
        *,
        session_id,
        user,
        session,
        retrieval_mode,
        thread_id,
        token_callback=None,
        event_callback=None,
    ):
        if event_callback:
            await event_callback("node_start", "planner", {})
            await event_callback("node_end", "planner", {"ms": 5})
            await event_callback("node_start", "writer", {})
        tokens = ["第一段：", "两融余额", "整体平稳", " [E1]。"]
        if token_callback:
            for tok in tokens:
                await token_callback(tok)
        if event_callback:
            await event_callback("node_end", "writer", {"ms": 12})
        return {
            "answer": "".join(tokens),
            "evidence_map": {"E1": {"kind": "tool_result", "content": {"status": "ok"}}},
            "trace": [{"node": "planner", "ms": 5}, {"node": "writer", "ms": 12}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "cached_tokens": 0, "latency_ms": 17},
            "guard_flags": [],
        }


class PausableSlowGraph:
    def __init__(self) -> None:
        self.tokens_emitted = asyncio.Event()
        self.release_gate = asyncio.Event()

    async def run(
        self,
        message,
        *,
        session_id,
        user,
        session,
        retrieval_mode,
        thread_id,
        token_callback=None,
        event_callback=None,
    ):
        if event_callback:
            await event_callback("node_start", "writer", {})
        if token_callback:
            await token_callback("第一段分析内容 ")
            await token_callback("第二段正在生成...")
        self.tokens_emitted.set()
        await self.release_gate.wait()
        if token_callback:
            await token_callback(" 尾段完成")
        if event_callback:
            await event_callback("node_end", "writer", {"ms": 50})
        return {
            "answer": "第一段分析内容 第二段正在生成... 尾段完成",
            "evidence_map": {},
            "trace": [{"node": "writer", "ms": 50}],
            "usage": {},
            "guard_flags": [],
        }


@pytest.fixture
async def stream_env(tmp_path: Path):
    db_file = tmp_path / "s3_stream.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add_all([
            AppUser(
                username="advisor_s3",
                password_hash=hash_password(ADVISOR_PASSWORD),
                role="advisor",
                allowed_client_ids=["syn-user-0001"],
            ),
            AppUser(
                username="other_s3",
                password_hash=hash_password(ADVISOR_PASSWORD),
                role="advisor",
                allowed_client_ids=["syn-user-0002"],
            ),
        ])
        await session.commit()

    async def override_session():
        async with factory() as session:
            yield session

    prev_graph = getattr(app.state, "agent_graph", None)
    prev_coord = getattr(app.state, "coordination", None)
    prev_mgr = getattr(app.state, "chat_stream_manager", None)

    coord = CoordinationStore(redis_url="")
    mgr = ChatStreamManager()
    app.state.coordination = coord
    app.state.chat_stream_manager = mgr
    app.dependency_overrides[get_session] = override_session

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login1 = await client.post("/api/auth/login", json={"username": "advisor_s3", "password": ADVISOR_PASSWORD})
        headers1 = {"Authorization": f"Bearer {login1.json()['access_token']}"}
        login2 = await client.post("/api/auth/login", json={"username": "other_s3", "password": ADVISOR_PASSWORD})
        headers2 = {"Authorization": f"Bearer {login2.json()['access_token']}"}
        yield client, headers1, headers2, mgr

    await mgr.shutdown()
    app.state.agent_graph = prev_graph
    app.state.coordination = prev_coord
    app.state.chat_stream_manager = prev_mgr
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_stream_emits_sequential_ids_and_replays_from_last_event_id(stream_env):
    client, headers1, headers2, _ = stream_env
    app.state.agent_graph = MultiTokenGraph()

    resp = await client.post(
        "/api/chat/stream",
        json={"message": "请分析今日两融余额", "retrieval_mode": "bm25"},
        headers=headers1,
    )
    assert resp.status_code == 200
    frames = _parse_sse(resp.text)
    ids = [f["id"] for f in frames]
    assert ids == list(range(1, len(frames) + 1))

    session_info = next(f for f in frames if f["event"] == "session_info")
    run_id = session_info["payload"]["run_id"]
    assert isinstance(run_id, str) and len(run_id) >= 8

    # Replay via Last-Event-ID header: must return strictly id > 4 with zero duplicates.
    cutoff = 4
    resumed = await client.get(
        f"/api/chat/runs/{run_id}/stream",
        headers={**headers1, "Last-Event-ID": str(cutoff)},
    )
    assert resumed.status_code == 200
    replayed = _parse_sse(resumed.text)
    expected_tail = [f for f in frames if f["id"] > cutoff]
    assert [f["id"] for f in replayed] == [f["id"] for f in expected_tail]
    assert [f["event"] for f in replayed] == [f["event"] for f in expected_tail]
    assert replayed[-1]["event"] == "done"
    assert replayed[-1]["payload"]["status"] == "completed"

    # Cross-user access must be rejected with 403.
    forbidden_resume = await client.get(f"/api/chat/runs/{run_id}/stream", headers=headers2)
    assert forbidden_resume.status_code == 403
    forbidden_stop = await client.post(f"/api/chat/runs/{run_id}/stop", headers=headers2)
    assert forbidden_stop.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_active_run_discovery_and_graceful_stop_persists_partial_content(stream_env, monkeypatch, remote):
    client, headers1, _, _ = stream_env
    slow_graph = PausableSlowGraph()
    app.state.agent_graph = slow_graph

    # Create a session first so we know its session_id before streaming.
    created = await client.post("/api/sessions", json={"title": "长研报生成"}, headers=headers1)
    assert created.status_code == 200
    session_id = created.json()["id"]

    # Launch /api/chat/stream in the background while the slow graph pauses mid-generation.
    stream_task = asyncio.create_task(
        client.post(
            "/api/chat/stream",
            json={"session_id": session_id, "message": "生成深度分析报告", "retrieval_mode": "bm25"},
            headers=headers1,
        )
    )
    await asyncio.wait_for(slow_graph.tokens_emitted.wait(), timeout=5.0)

    # While running, /active-run must expose the live run_id so a refreshed page can re-attach.
    active_resp = await client.get(f"/api/chat/sessions/{session_id}/active-run", headers=headers1)
    assert active_resp.status_code == 200
    active_body = active_resp.json()
    assert active_body["active"] is True
    run_id = active_body["run"]["run_id"]

    # Gracefully stop the run mid-stream.
    with monkeypatch.context() as patch:
        if remote:
            patch.setattr(app.state, "chat_stream_manager", ChatStreamManager())
        stop_resp = await client.post(f"/api/chat/runs/{run_id}/stop", headers=headers1)
    assert stop_resp.status_code == 200
    assert stop_resp.json()["stopped"] is True
    assert stop_resp.json()["status"] == ("stopping" if remote else "stopped_by_user")

    # Original SSE stream should finish cleanly with done(status="stopped_by_user") and partial answer.
    stream_resp = await asyncio.wait_for(stream_task, timeout=5.0)
    assert stream_resp.status_code == 200
    frames = _parse_sse(stream_resp.text)
    done_frame = next(f for f in frames if f["event"] == "done")
    assert done_frame["payload"]["status"] == "stopped_by_user"
    assert done_frame["payload"]["answer"] == "第一段分析内容 第二段正在生成..."

    # Partial content must be persisted in PostgreSQL/SQLite so refreshing doesn't lose generated text.
    msgs_resp = await client.get(f"/api/sessions/{session_id}/messages", headers=headers1)
    assert msgs_resp.status_code == 200
    msgs = msgs_resp.json()
    assert msgs[-1]["role"] == "assistant"
    assert msgs[-1]["content"] == "第一段分析内容 第二段正在生成..."
    assert msgs[-1]["metadata_json"]["status"] == "stopped_by_user"
    assert msgs[-1]["metadata_json"]["stopped_by_user"] is True

    # After stopping, active-run must report inactive.
    after_active = await client.get(f"/api/chat/sessions/{session_id}/active-run", headers=headers1)
    assert after_active.status_code == 200
    assert after_active.json()["active"] is False


@pytest.mark.asyncio
async def test_chat_subscription_delivers_live_event_after_heartbeat(monkeypatch):
    coordination = CoordinationStore(redis_url="")
    manager = ChatStreamManager()
    monkeypatch.setattr(chat_manager_module, "SSE_HEARTBEAT_SECONDS", 0.01)
    channel = "chat:stream:notify:idle"
    async with aclosing(manager.iter_events("idle", coordination=coordination)) as events:
        assert (await asyncio.wait_for(anext(events), timeout=1))["event"] == "ping"
        done = {"id": 1, "event": "done", "data": {}}
        # Publish without appending to the replay log so only the original subscription can deliver it.
        await coordination.publish_event(channel, done)
        assert await asyncio.wait_for(anext(events), timeout=1) == done


@pytest.mark.asyncio
async def test_stop_after_final_commit_keeps_one_assistant_message(stream_env, monkeypatch):
    client, headers, _, _ = stream_env
    app.state.agent_graph = MultiTokenGraph()
    persisted = asyncio.Event()
    release = asyncio.Event()
    save = chat_manager_module._save_assistant_message

    async def pause_after_commit(*args):
        message = await save(*args)
        persisted.set()
        await release.wait()
        return message

    monkeypatch.setattr(chat_manager_module, "_save_assistant_message", pause_after_commit)
    created = await client.post("/api/sessions", headers=headers, json={"title": "Final commit"})
    session_id = created.json()["id"]
    stream = asyncio.create_task(client.post(
        "/api/chat/stream", headers=headers, json={"session_id": session_id, "message": "Generate"},
    ))
    try:
        await asyncio.wait_for(persisted.wait(), timeout=2)
        active = await client.get(f"/api/chat/sessions/{session_id}/active-run", headers=headers)
        run_id = active.json()["run"]["run_id"]
        stopped = await client.post(f"/api/chat/runs/{run_id}/stop", headers=headers)
        assert stopped.status_code == 200
        assert stopped.json()["stopped"] is False
    finally:
        release.set()
        response = await asyncio.wait_for(stream, timeout=2)
    assert _parse_sse(response.text)[-1]["payload"]["status"] == "completed"
    messages = await client.get(f"/api/sessions/{session_id}/messages", headers=headers)
    assert [row["role"] for row in messages.json()] == ["user", "assistant"]
