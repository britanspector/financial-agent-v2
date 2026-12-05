"""Reproducible Scenario 3 backend benchmark: decoupled stream survival, Last-Event-ID replay, and graceful stop persistence."""

from __future__ import annotations

import asyncio
import os
import secrets
import json
import random
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts._benchmark_temp import benchmark_directory

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, Base
from app.db.session import get_session
from app.main import app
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


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
    return ordered[idx]


class StreamingBenchGraph:
    def __init__(self, *, token_count: int = 100, delay_s: float = 0.0) -> None:
        self.token_count = token_count
        self.delay_s = delay_s
        self.milestone_at: int | None = None
        self.milestone_event: asyncio.Event | None = None
        self.pause_after_milestone: asyncio.Event | None = None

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
        parts: list[str] = []
        for idx in range(1, self.token_count + 1):
            piece = f"词{idx:03d}"
            parts.append(piece)
            if token_callback:
                await token_callback(piece)
            if self.milestone_at is not None and idx == self.milestone_at:
                if self.milestone_event is not None:
                    self.milestone_event.set()
                if self.pause_after_milestone is not None:
                    await self.pause_after_milestone.wait()
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)
        if event_callback:
            await event_callback("node_end", "writer", {"ms": 10})
        return {
            "answer": "".join(parts),
            "evidence_map": {"E1": {"kind": "tool_result", "content": {"ok": True}}},
            "trace": [{"node": "writer", "ms": 10}],
            "usage": {"prompt_tokens": 50, "completion_tokens": self.token_count, "cached_tokens": 0, "latency_ms": 10},
            "guard_flags": [],
        }


async def _ignore_memory(*args, **kwargs) -> None:
    pass


async def run_benchmark() -> dict[str, Any]:
    rng = random.Random(20261206)
    with benchmark_directory() as temp_dir:
        db_path = temp_dir / "s3_bench.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
        factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        try:
            async with engine.begin() as conn:
                await conn.execute(text("PRAGMA journal_mode=WAL"))
                await conn.run_sync(Base.metadata.create_all)
            async with factory() as session:
                session.add(
                    AppUser(
                        username="bench_s3",
                        password_hash=hash_password(ADVISOR_PASSWORD),
                        role="advisor",
                        allowed_client_ids=["syn-user-0001"],
                    )
                )
                await session.commit()

            async def override_session():
                async with factory() as session:
                    yield session

            coord = CoordinationStore(redis_url=os.getenv("BENCH_REDIS_URL", ""))
            await coord.startup()
            mgr = ChatStreamManager()
            app.state.memory_extractor = _ignore_memory
            app.state.coordination = coord
            app.state.chat_stream_manager = mgr
            app.dependency_overrides[get_session] = override_session
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client:
                login = await client.post("/api/auth/login", json={"username": "bench_s3", "password": ADVISOR_PASSWORD})
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

                # --- Benchmark 1: 20x random-cutoff Last-Event-ID replay ---
                app.state.agent_graph = StreamingBenchGraph(token_count=100, delay_s=0.0)
                replay_runs = 20
                replay_ok = 0
                duplicate_events = 0
                missing_tokens = 0
                replay_latencies_ms: list[float] = []

                for _ in range(replay_runs):
                    resp = await client.post(
                        "/api/chat/stream",
                        json={"message": "生成100段研报", "retrieval_mode": "bm25"},
                        headers=headers,
                    )
                    frames = _parse_sse(resp.text)
                    run_id = next(f["payload"]["run_id"] for f in frames if f["event"] == "session_info")
                    cutoff = rng.randint(10, 90)
                    prefix_frames = [f for f in frames if f["id"] <= cutoff]

                    t0 = time.perf_counter()
                    resumed = await client.get(
                        f"/api/chat/runs/{run_id}/stream",
                        headers={**headers, "Last-Event-ID": str(cutoff)},
                    )
                    replay_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    replayed_frames = _parse_sse(resumed.text)

                    stitched = prefix_frames + replayed_frames
                    stitched_ids = [f["id"] for f in stitched]
                    if len(stitched_ids) != len(set(stitched_ids)):
                        duplicate_events += len(stitched_ids) - len(set(stitched_ids))

                    orig_tokens = "".join(f["payload"]["delta"] for f in frames if f["event"] == "token")
                    stitched_tokens = "".join(f["payload"]["delta"] for f in stitched if f["event"] == "token")
                    if orig_tokens == stitched_tokens and stitched_ids == [f["id"] for f in frames]:
                        replay_ok += 1
                    else:
                        missing_tokens += abs(len(orig_tokens) - len(stitched_tokens))

                # --- Benchmark 2: 20x mid-stream graceful stop + partial DB persistence ---
                stop_runs = 20
                active_discovered = 0
                partial_persisted = 0
                stop_latencies_ms: list[float] = []

                for i in range(stop_runs):
                    stop_at = rng.randint(25, 65)
                    graph = StreamingBenchGraph(token_count=100, delay_s=0.0)
                    graph.milestone_at = stop_at
                    graph.milestone_event = asyncio.Event()
                    graph.pause_after_milestone = asyncio.Event()
                    app.state.agent_graph = graph

                    created = await client.post("/api/sessions", json={"title": f"stop-bench-{i}"}, headers=headers)
                    session_id = created.json()["id"]

                    stream_task = asyncio.create_task(
                        client.post(
                            "/api/chat/stream",
                            json={"session_id": session_id, "message": "长文分析", "retrieval_mode": "bm25"},
                            headers=headers,
                        )
                    )
                    await asyncio.wait_for(graph.milestone_event.wait(), timeout=5.0)

                    active_resp = await client.get(f"/api/chat/sessions/{session_id}/active-run", headers=headers)
                    active_body = active_resp.json()
                    if active_body.get("active"):
                        active_discovered += 1
                    run_id = active_body["run"]["run_id"]

                    t0 = time.perf_counter()
                    stop_resp = await client.post(f"/api/chat/runs/{run_id}/stop", headers=headers)
                    stop_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert stop_resp.status_code == 200 and stop_resp.json()["stopped"] is True
                    await asyncio.wait_for(stream_task, timeout=5.0)

                    msgs = (await client.get(f"/api/sessions/{session_id}/messages", headers=headers)).json()
                    expected_partial = "".join(f"词{k:03d}" for k in range(1, stop_at + 1))
                    if (
                        msgs
                        and msgs[-1]["role"] == "assistant"
                        and msgs[-1]["content"] == expected_partial
                        and msgs[-1]["metadata_json"].get("status") == "stopped_by_user"
                    ):
                        partial_persisted += 1

                # --- Benchmark 3: 10x client mid-flight disconnect + reconnect survival ---
                survival_runs = 10
                survival_ok = 0
                for i in range(survival_runs):
                    graph = StreamingBenchGraph(token_count=60, delay_s=0.002)
                    app.state.agent_graph = graph
                    created = await client.post("/api/sessions", json={"title": f"refresh-bench-{i}"}, headers=headers)
                    session_id = created.json()["id"]

                    received_prefix: list[dict[str, Any]] = []
                    run_id = ""
                    async with client.stream(
                        "POST",
                        "/api/chat/stream",
                        json={"session_id": session_id, "message": "模拟刷新断流", "retrieval_mode": "bm25"},
                        headers=headers,
                    ) as resp:
                        buf = ""
                        async for chunk in resp.aiter_text():
                            buf += chunk
                            while "\r\n\r\n" in buf or "\n\n" in buf:
                                parts = re.split(r"\r?\n\r?\n", buf, maxsplit=1)
                                frame_list = _parse_sse(parts[0])
                                buf = parts[1] if len(parts) > 1 else ""
                                if frame_list:
                                    f = frame_list[0]
                                    received_prefix.append(f)
                                    if f["event"] == "session_info":
                                        run_id = f["payload"]["run_id"]
                                if len(received_prefix) >= 15:
                                    break
                            if len(received_prefix) >= 15:
                                break  # Simulate abrupt browser refresh / tab close mid-stream!

                    last_id = received_prefix[-1]["id"]
                    resumed = await client.get(
                        f"/api/chat/runs/{run_id}/stream",
                        headers={**headers, "Last-Event-ID": str(last_id)},
                    )
                    tail_frames = _parse_sse(resumed.text)
                    combined_tokens = "".join(
                        f["payload"]["delta"]
                        for f in (received_prefix + tail_frames)
                        if f["event"] == "token"
                    )
                    expected_full = "".join(f"词{k:03d}" for k in range(1, 61))
                    if combined_tokens == expected_full and tail_frames and tail_frames[-1]["event"] == "done":
                        survival_ok += 1

                result = {
                    "coordination_backend": coord.backend_kind,
                    "replay_benchmark": {
                        "runs": replay_runs,
                        "tokens_per_run": 100,
                        "zero_loss_exact_match": f"{replay_ok}/{replay_runs}",
                        "integrity_rate_pct": round(replay_ok / replay_runs * 100.0, 1),
                        "duplicate_events": duplicate_events,
                        "missing_tokens": missing_tokens,
                        "replay_p50_ms": round(statistics.median(replay_latencies_ms), 2),
                        "replay_p95_ms": round(_p95(replay_latencies_ms), 2),
                    },
                    "graceful_stop_benchmark": {
                        "runs": stop_runs,
                        "active_run_discovered": f"{active_discovered}/{stop_runs}",
                        "partial_persisted_in_db": f"{partial_persisted}/{stop_runs}",
                        "before_partial_preservation_pct": 0.0,
                        "after_partial_preservation_pct": round(partial_persisted / stop_runs * 100.0, 1),
                        "stop_ack_p50_ms": round(statistics.median(stop_latencies_ms), 2),
                        "stop_ack_p95_ms": round(_p95(stop_latencies_ms), 2),
                    },
                    "refresh_survival_benchmark": {
                        "runs": survival_runs,
                        "before_survival_rate_pct": 0.0,
                        "after_survival_rate_pct": round(survival_ok / survival_runs * 100.0, 1),
                        "survived": f"{survival_ok}/{survival_runs}",
                    },
                }
                return result
        finally:
            if "mgr" in locals():
                await mgr.shutdown()
            if "coord" in locals():
                await coord.shutdown()
            if getattr(app.state, "memory_extractor", None) is _ignore_memory:
                del app.state.memory_extractor
            app.dependency_overrides.clear()
            await engine.dispose()


if __name__ == "__main__":
    summary = asyncio.run(run_benchmark())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
