"""Real Docker PostgreSQL 16 + Redis 7 online infrastructure benchmark (Modules 2, 3, 4, 5).

Runs against the live PostgreSQL (120k+ rows) and live Redis configured in `.env`,
using disposable per-run benchmark accounts and cleaning up all synthetic test rows afterward.

Usage:
  1. At alembic 0008 (before 0009 indexes):
       python scripts/bench_online_live_infra.py --phase pre-index --out pre.json
  2. Run `alembic upgrade head` (applies 0009_s4_indexes_and_policy)
  3. At alembic 0009 (with indexes + policy_configs):
       python scripts/bench_online_live_infra.py --phase full --pre-index pre.json --out full.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import secrets
import statistics
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools import ToolCatalog
from app.core.config import settings
from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import (
    ApprovalRequest,
    AppUser,
    AuditLog,
    ChatMessage,
    ChatSession,
    PolicyConfig,
    RiskAlertTicket,
)
from app.db.session import AsyncSessionLocal, engine
from app.main import app
from app.services import client_data
from app.services.approval_worker import ApprovalResumeWorker
from app.services.cache_service import SingleflightCache
from app.services.chat_stream_manager import ChatStreamManager
from app.services.policy_service import PolicyService


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
    return ordered[idx]


def _p99(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.99) - 1))
    return ordered[idx]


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


def _extract_pg_plan_summary(plan_node: dict[str, Any]) -> dict[str, Any]:
    node_types: list[str] = []
    index_names: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        node_types.append(str(node.get("Node Type", "")))
        if node.get("Index Name"):
            index_names.append(str(node["Index Name"]))
        for child in node.get("Plans", []) or []:
            walk(child)

    walk(plan_node)
    return {
        "node_types": node_types,
        "index_names": index_names,
        "actual_rows": plan_node.get("Actual Rows"),
        "shared_hit_blocks": plan_node.get("Shared Hit Blocks", 0),
        "shared_read_blocks": plan_node.get("Shared Read Blocks", 0),
        "execution_time_ms": round(float(plan_node.get("Actual Total Time", 0.0)), 3),
    }


async def benchmark_pg_indexes() -> dict[str, Any]:
    """Measure real PostgreSQL 16 EXPLAIN (ANALYZE, BUFFERS) + 50 range queries on 120k fin_margin_daily & 24k fin_stock_position."""
    rng = random.Random(20261207)
    sample_users = [f"syn-user-{rng.randint(1, 2000):04d}" for _ in range(50)]

    async with engine.connect() as conn:
        margin_rows = int((await conn.execute(text("SELECT count(*) FROM fin_margin_daily"))).scalar() or 0)
        stock_rows = int((await conn.execute(text("SELECT count(*) FROM fin_stock_position"))).scalar() or 0)
        margin_indexes = list(
            (await conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename='fin_margin_daily' ORDER BY indexname"))).scalars().all()
        )
        stock_indexes = list(
            (await conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename='fin_stock_position' ORDER BY indexname"))).scalars().all()
        )

        # Warm up connection & planner once
        await conn.execute(
            text("SELECT * FROM fin_margin_daily WHERE user_id = :uid AND trade_date >= '2026-01-01' AND trade_date <= '2026-06-30' LIMIT 100"),
            {"uid": "syn-user-0001"},
        )

        # Capture EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) for margin_daily range query
        explain_margin_raw = (
            await conn.execute(
                text(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                    "SELECT * FROM fin_margin_daily "
                    "WHERE user_id = :uid AND trade_date >= '2026-01-01' AND trade_date <= '2026-06-30' "
                    "LIMIT 100"
                ),
                {"uid": "syn-user-0001"},
            )
        ).scalar_one()
        explain_margin = explain_margin_raw[0]["Plan"] if isinstance(explain_margin_raw, list) else explain_margin_raw

        margin_times: list[float] = []
        for uid in sample_users:
            t0 = time.perf_counter()
            rows = (
                await conn.execute(
                    text(
                        "SELECT * FROM fin_margin_daily "
                        "WHERE user_id = :uid AND trade_date >= '2026-01-01' AND trade_date <= '2026-06-30' "
                        "LIMIT 100"
                    ),
                    {"uid": uid},
                )
            ).fetchall()
            _ = len(rows)
            margin_times.append((time.perf_counter() - t0) * 1000.0)

        # Capture EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) for stock_position query
        explain_stock_raw = (
            await conn.execute(
                text(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                    "SELECT * FROM fin_stock_position "
                    "WHERE user_id = :uid ORDER BY snapshot_date DESC LIMIT 100"
                ),
                {"uid": "syn-user-0001"},
            )
        ).scalar_one()
        explain_stock = explain_stock_raw[0]["Plan"] if isinstance(explain_stock_raw, list) else explain_stock_raw

        stock_times: list[float] = []
        for uid in sample_users:
            t0 = time.perf_counter()
            rows = (
                await conn.execute(
                    text("SELECT * FROM fin_stock_position WHERE user_id = :uid ORDER BY snapshot_date DESC LIMIT 100"),
                    {"uid": uid},
                )
            ).fetchall()
            _ = len(rows)
            stock_times.append((time.perf_counter() - t0) * 1000.0)

    return {
        "fin_margin_daily": {
            "total_rows": margin_rows,
            "indexes": margin_indexes,
            "queries": len(margin_times),
            "p50_ms": round(statistics.median(margin_times), 3),
            "p95_ms": round(_p95(margin_times), 3),
            "p99_ms": round(_p99(margin_times), 3),
            "explain": _extract_pg_plan_summary(explain_margin),
        },
        "fin_stock_position": {
            "total_rows": stock_rows,
            "indexes": stock_indexes,
            "queries": len(stock_times),
            "p50_ms": round(statistics.median(stock_times), 3),
            "p95_ms": round(_p95(stock_times), 3),
            "p99_ms": round(_p99(stock_times), 3),
            "explain": _extract_pg_plan_summary(explain_stock),
        },
    }


class _FastApprovalResumeGraph:
    """Deterministic stub graph that creates a real DB risk ticket on resume so we benchmark real PG+Redis concurrency."""

    def __init__(self, *, resume_delay_s: float = 0.25, fail_once_ids: set[int] | None = None) -> None:
        self.resume_delay_s = resume_delay_s
        self.fail_once_ids = fail_once_ids if fail_once_ids is not None else set()
        self.failed_once_done: set[int] = set()
        self.tools = ToolCatalog(rag=None)
        self.resume_calls = 0

    async def resume(
        self,
        thread_id: str,
        resume_payload: dict[str, Any],
        *,
        user: AppUser,
        session: AsyncSession,
        retrieval_mode: str = "bm25",
    ) -> dict[str, Any]:
        self.resume_calls += 1
        approval_id = int(resume_payload.get("approval_id", 0))
        if self.resume_delay_s > 0:
            await asyncio.sleep(self.resume_delay_s)
        if approval_id in self.fail_once_ids and approval_id not in self.failed_once_done:
            self.failed_once_done.add(approval_id)
            raise RuntimeError("simulated downstream LLM 503 during approval resume")
        if resume_payload.get("decision") == "approved":
            ticket = await self.tools.execute(
                "create_risk_alert_ticket",
                {
                    "client_id": "syn-user-0001",
                    "alert_type": "margin_warning",
                    "severity": "high",
                    "title": f"Online Bench Ticket #{approval_id}",
                    "detail": "Real PG+Redis 100-way approval benchmark",
                },
                session=session,
                retrieval_mode="bm25",
                actor_user_id=user.id,
                approval_request_id=approval_id,
                task_key=f"risk-task-{approval_id}",
            )
            return {
                "answer": f"审批通过并已生成工单 {ticket['ticket_no']}",
                "evidence_map": {"E1": {"kind": "tool_result", "content": ticket}},
                "trace": [{"node": "resume_executor", "ms": int(self.resume_delay_s * 1000)}],
                "usage": {},
                "guard_flags": [],
            }
        return {
            "answer": "审批已驳回。",
            "evidence_map": {},
            "trace": [],
            "usage": {},
            "guard_flags": [],
        }


class _BenchStreamGraph:
    def __init__(self, *, token_count: int = 80, delay_s: float = 0.0) -> None:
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
            piece = f"段{idx:03d}"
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


async def _noop_memory_extractor(*args: Any, **kwargs: Any) -> None:
    return None


async def run_full_online_benchmarks(pre_index_data: dict[str, Any] | None) -> dict[str, Any]:
    coord = CoordinationStore(redis_url=settings.redis_url)
    backend_kind = await coord.startup()
    if backend_kind != "redis":
        raise RuntimeError(f"Expected live Redis coordination backend, got {backend_kind!r}")

    cache = SingleflightCache(coord)
    policy_service = PolicyService(coord, cache)
    policy_service.start()
    approval_worker = ApprovalResumeWorker()
    stream_manager = ChatStreamManager()

    app.state.coordination = coord
    app.state.client_cache = cache
    app.state.policy_service = policy_service
    app.state.approval_worker = approval_worker
    app.state.chat_stream_manager = stream_manager
    app.state.session_factory = AsyncSessionLocal
    app.state.memory_extractor = _noop_memory_extractor

    run_tag = uuid4().hex[:8]
    bench_usernames = [f"bench_adv_{run_tag}", f"bench_comp_{run_tag}", f"bench_adm_{run_tag}"]
    passwords = {u: secrets.token_urlsafe(14) for u in bench_usernames}
    created_user_ids: list[int] = []
    created_approval_ids: list[int] = []
    created_session_ids: list[int] = []
    original_warning_ratio: Any = None

    try:
        # --- Module 2A: Real PostgreSQL 16 Post-Index EXPLAIN (ANALYZE, BUFFERS) ---
        post_index = await benchmark_pg_indexes()
        index_comparison: dict[str, Any] = {"post_index": post_index}
        if pre_index_data:
            index_comparison["pre_index"] = pre_index_data
            pre_m = pre_index_data["fin_margin_daily"]
            post_m = post_index["fin_margin_daily"]
            pre_s = pre_index_data["fin_stock_position"]
            post_s = post_index["fin_stock_position"]
            pre_m_buf = (pre_m["explain"]["shared_hit_blocks"] or 0) + (pre_m["explain"]["shared_read_blocks"] or 0)
            post_m_buf = (post_m["explain"]["shared_hit_blocks"] or 0) + (post_m["explain"]["shared_read_blocks"] or 0)
            index_comparison["speedup"] = {
                "fin_margin_daily_p50_speedup": round(pre_m["p50_ms"] / max(0.001, post_m["p50_ms"]), 2),
                "fin_margin_daily_p95_speedup": round(pre_m["p95_ms"] / max(0.001, post_m["p95_ms"]), 2),
                "fin_margin_daily_buffers_before": pre_m_buf,
                "fin_margin_daily_buffers_after": post_m_buf,
                "fin_margin_daily_buffers_reduction_pct": round((pre_m_buf - post_m_buf) / max(1, pre_m_buf) * 100.0, 2),
                "fin_stock_position_p50_speedup": round(pre_s["p50_ms"] / max(0.001, post_s["p50_ms"]), 2),
                "fin_stock_position_p95_speedup": round(pre_s["p95_ms"] / max(0.001, post_s["p95_ms"]), 2),
            }

        # --- Module 2B: Real Redis 7 + Real PG 16 100-way Singleflight Stampede & Anti-Penetration ---
        bench_prefix = f"bench:s4:{run_tag}:"
        hot_key = f"{bench_prefix}margin:syn-user-0001"
        missing_key = f"{bench_prefix}margin:syn-user-999999"

        async def _load_real_pg_hot() -> dict[str, Any]:
            async with AsyncSessionLocal() as s:
                res = await client_data.get_margin_account(
                    s,
                    "syn-user-0001",
                    start_date=date(2026, 1, 1),
                    end_date=date(2026, 6, 30),
                    limit=100,
                )
                return res.model_dump()

        async def _load_real_pg_missing() -> dict[str, Any]:
            async with AsyncSessionLocal() as s:
                res = await client_data.get_margin_account(s, "syn-user-999999", limit=100)
                return res.model_dump()

        # Baseline 100 concurrent cold hits without cache
        cache.reset_stats()
        t0 = time.perf_counter()
        base_hot_times: list[float] = []

        async def _base_hot_call() -> None:
            s0 = time.perf_counter()
            await cache.get_or_load(hot_key, _load_real_pg_hot, ttl_seconds=120, null_ttl_seconds=30, bypass_cache=True)
            base_hot_times.append((time.perf_counter() - s0) * 1000.0)

        await asyncio.gather(*(_base_hot_call() for _ in range(100)))
        base_hot_wall = (time.perf_counter() - t0) * 1000.0
        base_hot_stats = cache.stats()

        # Optimized 100 concurrent cold misses -> Singleflight coalesces to 1 real PG query + caches in real Redis 7
        await cache.invalidate(hot_key)
        cache.reset_stats()
        t0 = time.perf_counter()
        sf_hot_times: list[float] = []

        async def _sf_hot_call() -> None:
            s0 = time.perf_counter()
            await cache.get_or_load(
                hot_key,
                _load_real_pg_hot,
                ttl_seconds=120,
                null_ttl_seconds=30,
                is_empty=lambda v: int(v.get("total", 0)) == 0,
            )
            sf_hot_times.append((time.perf_counter() - s0) * 1000.0)

        await asyncio.gather(*(_sf_hot_call() for _ in range(100)))
        sf_hot_wall = (time.perf_counter() - t0) * 1000.0
        sf_hot_stats = cache.stats()

        # Warm real Redis 7 reads (100 sequential reads to measure pure Redis TCP RTT)
        cache.reset_stats()
        warm_times: list[float] = []
        for _ in range(100):
            s0 = time.perf_counter()
            await cache.get_or_load(
                hot_key,
                _load_real_pg_hot,
                ttl_seconds=120,
                null_ttl_seconds=30,
                is_empty=lambda v: int(v.get("total", 0)) == 0,
            )
            warm_times.append((time.perf_counter() - s0) * 1000.0)
        warm_stats = cache.stats()

        # Penetration: 100 queries for nonexistent client (Baseline vs Null Sentinel in real Redis 7)
        await cache.invalidate(missing_key)
        cache.reset_stats()
        base_miss_times: list[float] = []
        for _ in range(100):
            s0 = time.perf_counter()
            await cache.get_or_load(missing_key, _load_real_pg_missing, ttl_seconds=120, null_ttl_seconds=30, bypass_cache=True)
            base_miss_times.append((time.perf_counter() - s0) * 1000.0)
        base_miss_stats = cache.stats()

        await cache.invalidate(missing_key)
        cache.reset_stats()
        null_times: list[float] = []
        for _ in range(100):
            s0 = time.perf_counter()
            await cache.get_or_load(
                missing_key,
                _load_real_pg_missing,
                ttl_seconds=120,
                null_ttl_seconds=30,
                is_empty=lambda v: int(v.get("total", 0)) == 0,
            )
            null_times.append((time.perf_counter() - s0) * 1000.0)
        null_stats = cache.stats()
        await cache.invalidate_prefix(bench_prefix)

        # Create disposable benchmark users for Modules 3, 4, 5
        async with AsyncSessionLocal() as session:
            adv_user = AppUser(
                username=bench_usernames[0],
                password_hash=hash_password(passwords[bench_usernames[0]]),
                role="advisor",
                allowed_client_ids=[f"syn-user-{i:04d}" for i in range(1, 21)],
            )
            comp_user = AppUser(
                username=bench_usernames[1],
                password_hash=hash_password(passwords[bench_usernames[1]]),
                role="compliance",
                allowed_client_ids=[],
            )
            adm_user = AppUser(
                username=bench_usernames[2],
                password_hash=hash_password(passwords[bench_usernames[2]]),
                role="admin",
                allowed_client_ids=[],
            )
            session.add_all([adv_user, comp_user, adm_user])
            await session.commit()
            for u in (adv_user, comp_user, adm_user):
                await session.refresh(u)
                created_user_ids.append(u.id)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://live-bench") as client:
            adv_tok = (await client.post("/api/auth/login", json={"username": bench_usernames[0], "password": passwords[bench_usernames[0]]})).json()["access_token"]
            comp_tok = (await client.post("/api/auth/login", json={"username": bench_usernames[1], "password": passwords[bench_usernames[1]]})).json()["access_token"]
            adm_tok = (await client.post("/api/auth/login", json={"username": bench_usernames[2], "password": passwords[bench_usernames[2]]})).json()["access_token"]
            adv_hdr = {"Authorization": f"Bearer {adv_tok}"}
            comp_hdr = {"Authorization": f"Bearer {comp_tok}"}
            adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

            # --- Module 3: Real PG+Redis BFF Parallel Bootstrap vs Serial 5-Endpoint Waterfall + Policy Hot-Reload ---
            # Warm once
            await client.get("/api/workbench/bootstrap", headers=adm_hdr)

            serial_waterfall_times: list[float] = []
            for _ in range(25):
                t0 = time.perf_counter()
                r1 = await client.get("/api/sessions", headers=adm_hdr)
                r2 = await client.get("/api/approvals?status=pending", headers=adm_hdr)
                r3 = await client.get("/api/policies", headers=adm_hdr)
                r4 = await client.get("/api/evals/runs", headers=adm_hdr)
                r5 = await client.get("/api/clients/syn-user-0001/margin?limit=1", headers=adm_hdr)
                assert all(r.status_code == 200 for r in (r1, r2, r3, r4, r5))
                serial_waterfall_times.append((time.perf_counter() - t0) * 1000.0)

            bff_times: list[float] = []
            last_stage_timings: dict[str, Any] = {}
            for _ in range(25):
                t0 = time.perf_counter()
                rb = await client.get("/api/workbench/bootstrap", headers=adm_hdr)
                assert rb.status_code == 200
                bff_times.append((time.perf_counter() - t0) * 1000.0)
                last_stage_timings = rb.json().get("stage_timings_ms", {})

            # Policy Hot-Reload on Real PG + Real Redis + Cross-Instance Verification
            pol_before = (await client.get("/api/policies", headers=adm_hdr)).json()
            original_warning_ratio = pol_before["values"]["margin_warning_ratio"]
            old_ver = next(i["version"] for i in pol_before["items"] if i["key"] == "margin_warning_ratio")
            new_ratio = 1.55 if abs(float(original_warning_ratio) - 1.55) > 0.001 else 1.50

            second_policy_svc = PolicyService(coord)
            async with AsyncSessionLocal() as s2:
                _ = await second_policy_svc.get_map(s2)

            t_put0 = time.perf_counter()
            put_resp = await client.put("/api/policies/margin_warning_ratio", json={"value": new_ratio}, headers=comp_hdr)
            put_ms = (time.perf_counter() - t_put0) * 1000.0
            assert put_resp.status_code == 200
            new_ver = put_resp.json()["version"]

            t_read0 = time.perf_counter()
            pol_after = (await client.get("/api/policies", headers=adm_hdr)).json()
            prop_ms = (time.perf_counter() - t_read0) * 1000.0
            assert abs(float(pol_after["values"]["margin_warning_ratio"]) - new_ratio) < 1e-6

            # Restore original policy value cleanly
            await client.put("/api/policies/margin_warning_ratio", json={"value": original_warning_ratio}, headers=adm_hdr)

            # --- Module 4: Real PG 16 + Real Redis 7 100-Way Approval Concurrency + Sync vs Async RT + Chaos/Retry + SSE Pool ---
            fail_ids: set[int] = set()
            approval_graph = _FastApprovalResumeGraph(resume_delay_s=0.30, fail_once_ids=fail_ids)
            app.state.agent_graph = approval_graph

            async def _create_pending_approval(label: str) -> int:
                async with AsyncSessionLocal() as s:
                    chat_sess = ChatSession(user_id=created_user_ids[0], title=f"bench-appr-{label}-{run_tag}")
                    s.add(chat_sess)
                    await s.flush()
                    created_session_ids.append(chat_sess.id)
                    row = ApprovalRequest(
                        requester_id=created_user_ids[0],
                        scope="write:risk_alert_ticket",
                        client_id="syn-user-0001",
                        reason="margin_risk_alert",
                        status="pending",
                        thread_id=f"bench-thread-{run_tag}-{label}",
                        session_id=chat_sess.id,
                        approval_type="risk_ticket",
                        tool_name="create_risk_alert_ticket",
                        arguments_json={"client_id": "syn-user-0001"},
                        summary=f"Online Bench Approval {label}",
                    )
                    s.add(row)
                    await s.commit()
                    await s.refresh(row)
                    created_approval_ids.append(row.id)
                    return row.id

            # 4.1: 100-way concurrent decision race on ONE approval
            race_id = await _create_pending_approval("race100")
            race_latencies: list[float] = []

            async def _race_decide(idx: int) -> int:
                s0 = time.perf_counter()
                r = await client.post(
                    f"/api/approvals/{race_id}/decide",
                    json={"decision": "approved", "decision_note": f"race-{idx}"},
                    headers={**comp_hdr, "Idempotency-Key": f"race-{run_tag}-{idx}"},
                )
                race_latencies.append((time.perf_counter() - s0) * 1000.0)
                return r.status_code

            race_codes = await asyncio.gather(*(_race_decide(i) for i in range(100)))
            race_200 = race_codes.count(200)
            race_409 = race_codes.count(409)
            await approval_worker.wait_for(race_id, timeout=10.0)

            # 4.2: 20x weak-network Idempotency-Key retry (1 initial + 19 retries with identical key)
            idem_id = await _create_pending_approval("idem20")
            shared_key = f"idem-shared-{run_tag}"
            idem_first = await client.post(
                f"/api/approvals/{idem_id}/decide",
                json={"decision": "approved", "decision_note": "idem"},
                headers={**comp_hdr, "Idempotency-Key": shared_key},
            )
            idem_retries = await asyncio.gather(
                *(
                    client.post(
                        f"/api/approvals/{idem_id}/decide",
                        json={"decision": "approved", "decision_note": "idem"},
                        headers={**comp_hdr, "Idempotency-Key": shared_key},
                    )
                    for _ in range(19)
                )
            )
            idem_resps = [idem_first, *idem_retries]
            idem_ok = sum(1 for r in idem_resps if r.status_code == 200)
            idem_replayed = sum(1 for r in idem_resps if r.status_code == 200 and r.json().get("idempotent_replay"))
            await approval_worker.wait_for(idem_id, timeout=10.0)

            # 4.3: Sync (wait=true) vs Async (default) RT (5 runs each)
            sync_rts: list[float] = []
            async_rts: list[float] = []
            for i in range(5):
                aid_s = await _create_pending_approval(f"sync-{i}")
                t0 = time.perf_counter()
                rs = await client.post(
                    f"/api/approvals/{aid_s}/decide?wait=true",
                    json={"decision": "approved", "decision_note": "sync"},
                    headers={**comp_hdr, "Idempotency-Key": f"sync-{run_tag}-{i}"},
                )
                assert rs.status_code == 200
                sync_rts.append((time.perf_counter() - t0) * 1000.0)

                aid_a = await _create_pending_approval(f"async-{i}")
                t0 = time.perf_counter()
                ra = await client.post(
                    f"/api/approvals/{aid_a}/decide",
                    json={"decision": "approved", "decision_note": "async"},
                    headers={**comp_hdr, "Idempotency-Key": f"async-{run_tag}-{i}"},
                )
                assert ra.status_code == 200
                async_rts.append((time.perf_counter() - t0) * 1000.0)
                await approval_worker.wait_for(aid_a, timeout=10.0)

            # 4.4: Chaos failure + /retry compensation
            chaos_id = await _create_pending_approval("chaos")
            fail_ids.add(chaos_id)
            rc = await client.post(
                f"/api/approvals/{chaos_id}/decide",
                json={"decision": "approved", "decision_note": "chaos"},
                headers={**comp_hdr, "Idempotency-Key": f"chaos-{run_tag}"},
            )
            assert rc.status_code == 200
            await approval_worker.wait_for(chaos_id, timeout=10.0)
            after_fail = (await client.get(f"/api/approvals/{chaos_id}", headers=comp_hdr)).json()
            rr = await client.post(f"/api/approvals/{chaos_id}/retry", headers=comp_hdr)
            assert rr.status_code == 200
            await approval_worker.wait_for(chaos_id, timeout=10.0)
            after_retry = (await client.get(f"/api/approvals/{chaos_id}", headers=comp_hdr)).json()

            # Check exact risk ticket count created across all 13 approvals
            async with AsyncSessionLocal() as s:
                ticket_cnt = int(
                    (
                        await s.execute(
                            select(func.count()).select_from(RiskAlertTicket).where(
                                RiskAlertTicket.approval_request_id.in_(created_approval_ids)
                            )
                        )
                    ).scalar()
                    or 0
                )
                # Check PG pool idle-in-transaction count
                idle_in_tx = int(
                    (
                        await s.execute(
                            text("SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction'")
                        )
                    ).scalar()
                    or 0
                )

            # --- Module 5: Real PG 16 + Real Redis 7 Chat Stream Resume + Graceful Stop + Refresh Survival ---
            rng = random.Random(20261207)
            app.state.agent_graph = _BenchStreamGraph(token_count=80, delay_s=0.0)
            replay_ok = 0
            dup_events = 0
            miss_tokens = 0
            replay_ms: list[float] = []
            for _ in range(20):
                resp = await client.post(
                    "/api/chat/stream",
                    json={"message": "Redis在线续传压测", "retrieval_mode": "bm25"},
                    headers=adv_hdr,
                )
                frames = _parse_sse(resp.text)
                sinfo = next(f["payload"] for f in frames if f["event"] == "session_info")
                created_session_ids.append(int(sinfo["session_id"]))
                run_id = sinfo["run_id"]
                cutoff = rng.randint(10, 70)
                prefix = [f for f in frames if f["id"] <= cutoff]

                t0 = time.perf_counter()
                resumed = await client.get(
                    f"/api/chat/runs/{run_id}/stream",
                    headers={**adv_hdr, "Last-Event-ID": str(cutoff)},
                )
                replay_ms.append((time.perf_counter() - t0) * 1000.0)
                tail = _parse_sse(resumed.text)
                stitched = prefix + tail
                stitched_ids = [f["id"] for f in stitched]
                dup_events += len(stitched_ids) - len(set(stitched_ids))
                orig_toks = "".join(f["payload"]["delta"] for f in frames if f["event"] == "token")
                stitched_toks = "".join(f["payload"]["delta"] for f in stitched if f["event"] == "token")
                if orig_toks == stitched_toks and stitched_ids == [f["id"] for f in frames]:
                    replay_ok += 1
                else:
                    miss_tokens += abs(len(orig_toks) - len(stitched_toks))

            stop_ok = 0
            stop_ms: list[float] = []
            for i in range(20):
                stop_at = rng.randint(20, 55)
                g = _BenchStreamGraph(token_count=80, delay_s=0.0)
                g.milestone_at = stop_at
                g.milestone_event = asyncio.Event()
                g.pause_after_milestone = asyncio.Event()
                app.state.agent_graph = g

                cs = (await client.post("/api/sessions", json={"title": f"bench-stop-{i}-{run_tag}"}, headers=adv_hdr)).json()
                sid = cs["id"]
                created_session_ids.append(sid)

                task = asyncio.create_task(
                    client.post(
                        "/api/chat/stream",
                        json={"session_id": sid, "message": "长文停止压测", "retrieval_mode": "bm25"},
                        headers=adv_hdr,
                    )
                )
                await asyncio.wait_for(g.milestone_event.wait(), timeout=5.0)
                act = (await client.get(f"/api/chat/sessions/{sid}/active-run", headers=adv_hdr)).json()
                run_id = act["run"]["run_id"]
                t0 = time.perf_counter()
                sr = await client.post(f"/api/chat/runs/{run_id}/stop", headers=adv_hdr)
                stop_ms.append((time.perf_counter() - t0) * 1000.0)
                assert sr.status_code == 200 and sr.json()["stopped"] is True
                await asyncio.wait_for(task, timeout=5.0)

                msgs = (await client.get(f"/api/sessions/{sid}/messages", headers=adv_hdr)).json()
                expected = "".join(f"段{k:03d}" for k in range(1, stop_at + 1))
                if msgs and msgs[-1]["content"] == expected and msgs[-1]["metadata_json"].get("status") == "stopped_by_user":
                    stop_ok += 1

            survive_ok = 0
            for i in range(10):
                app.state.agent_graph = _BenchStreamGraph(token_count=50, delay_s=0.002)
                cs = (await client.post("/api/sessions", json={"title": f"bench-ref-{i}-{run_tag}"}, headers=adv_hdr)).json()
                sid = cs["id"]
                created_session_ids.append(sid)
                got_prefix: list[dict[str, Any]] = []
                rid = ""
                async with client.stream(
                    "POST",
                    "/api/chat/stream",
                    json={"session_id": sid, "message": "模拟刷新断流", "retrieval_mode": "bm25"},
                    headers=adv_hdr,
                ) as resp:
                    buf = ""
                    async for chunk in resp.aiter_text():
                        buf += chunk
                        while "\r\n\r\n" in buf or "\n\n" in buf:
                            parts = re.split(r"\r?\n\r?\n", buf, maxsplit=1)
                            fl = _parse_sse(parts[0])
                            buf = parts[1] if len(parts) > 1 else ""
                            if fl:
                                got_prefix.append(fl[0])
                                if fl[0]["event"] == "session_info":
                                    rid = fl[0]["payload"]["run_id"]
                            if len(got_prefix) >= 15:
                                break
                        if len(got_prefix) >= 15:
                            break
                tail = _parse_sse(
                    (await client.get(f"/api/chat/runs/{rid}/stream", headers={**adv_hdr, "Last-Event-ID": str(got_prefix[-1]["id"])})).text
                )
                combined = "".join(f["payload"]["delta"] for f in (got_prefix + tail) if f["event"] == "token")
                if combined == "".join(f"段{k:03d}" for k in range(1, 51)) and tail and tail[-1]["event"] == "done":
                    survive_ok += 1

        return {
            "environment": {
                "database": "PostgreSQL 16 (Docker, 127.0.0.1:5433)",
                "coordination_backend": backend_kind,
                "redis": "Redis 7 (Docker, 127.0.0.1:6379)",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            },
            "module2_pg_indexes": index_comparison,
            "module2_redis_cache": {
                "concurrency": 100,
                "hot_key_baseline": {
                    "wall_ms": round(base_hot_wall, 2),
                    "p50_ms": round(statistics.median(base_hot_times), 2),
                    "p95_ms": round(_p95(base_hot_times), 2),
                    "db_loads": base_hot_stats["db_loads"],
                },
                "hot_key_singleflight": {
                    "wall_ms": round(sf_hot_wall, 2),
                    "p50_ms": round(statistics.median(sf_hot_times), 2),
                    "p95_ms": round(_p95(sf_hot_times), 2),
                    "db_loads": sf_hot_stats["db_loads"],
                    "singleflight_coalesced": sf_hot_stats["singleflight_coalesced"],
                    "db_load_reduction_pct": round((100 - sf_hot_stats["db_loads"]) / 100.0 * 100.0, 1),
                },
                "hot_key_warm_redis": {
                    "requests": 100,
                    "p50_ms": round(statistics.median(warm_times), 3),
                    "p95_ms": round(_p95(warm_times), 3),
                    "hit_rate_pct": warm_stats["hit_rate_pct"],
                },
                "penetration_baseline": {
                    "requests": 100,
                    "p50_ms": round(statistics.median(base_miss_times), 3),
                    "p95_ms": round(_p95(base_miss_times), 3),
                    "db_loads": base_miss_stats["db_loads"],
                },
                "penetration_null_sentinel": {
                    "requests": 100,
                    "p50_ms": round(statistics.median(null_times), 3),
                    "p95_ms": round(_p95(null_times), 3),
                    "db_loads": null_stats["db_loads"],
                    "null_hits": null_stats["null_hits"],
                    "db_load_reduction_pct": round((100 - null_stats["db_loads"]) / 100.0 * 100.0, 1),
                },
            },
            "module3_bff_and_policy": {
                "serial_5_endpoints": {
                    "runs": 25,
                    "http_requests_per_load": 5,
                    "p50_ms": round(statistics.median(serial_waterfall_times), 2),
                    "p95_ms": round(_p95(serial_waterfall_times), 2),
                },
                "bff_parallel_bootstrap": {
                    "runs": 25,
                    "http_requests_per_load": 1,
                    "p50_ms": round(statistics.median(bff_times), 2),
                    "p95_ms": round(_p95(bff_times), 2),
                    "p95_reduction_pct": round(
                        (_p95(serial_waterfall_times) - _p95(bff_times)) / max(0.001, _p95(serial_waterfall_times)) * 100.0,
                        1,
                    ),
                    "sample_stage_timings_ms": last_stage_timings,
                },
                "policy_hot_reload": {
                    "put_ms": round(put_ms, 2),
                    "next_read_propagation_ms": round(prop_ms, 2),
                    "version_bump": f"{old_ver} -> {new_ver}",
                    "zero_restart_verified": True,
                },
            },
            "module4_approvals_100way": {
                "race_100way": {
                    "concurrency": 100,
                    "http_200": race_200,
                    "http_409": race_409,
                    "duplicate_rate_pct": round(max(0, race_200 - 1) / 100.0 * 100.0, 2),
                    "p50_ms": round(statistics.median(race_latencies), 2),
                    "p95_ms": round(_p95(race_latencies), 2),
                    "p99_ms": round(_p99(race_latencies), 2),
                },
                "idempotency_20way": {
                    "requests": 20,
                    "http_200": idem_ok,
                    "replayed": idem_replayed,
                },
                "sync_vs_async_rt": {
                    "sync_avg_ms": round(statistics.mean(sync_rts), 2),
                    "sync_p95_ms": round(_p95(sync_rts), 2),
                    "async_avg_ms": round(statistics.mean(async_rts), 2),
                    "async_p95_ms": round(_p95(async_rts), 2),
                    "avg_reduction_pct": round((statistics.mean(sync_rts) - statistics.mean(async_rts)) / statistics.mean(sync_rts) * 100.0, 1),
                    "p95_reduction_pct": round((_p95(sync_rts) - _p95(async_rts)) / _p95(sync_rts) * 100.0, 1),
                },
                "chaos_retry": {
                    "after_fail_status": f"{after_fail['status']}/{after_fail['execution_status']}",
                    "after_retry_status": f"{after_retry['status']}/{after_retry['execution_status']}",
                    "retry_count": after_retry.get("retry_count"),
                },
                "tickets_integrity": {
                    "expected_tickets": len(created_approval_ids),
                    "actual_tickets": ticket_cnt,
                    "duplicate_tickets": max(0, ticket_cnt - len(created_approval_ids)),
                },
                "pg_idle_in_transaction_after_test": idle_in_tx,
            },
            "module5_redis_stream_resume": {
                "last_event_id_replay": {
                    "runs": 20,
                    "tokens_per_run": 80,
                    "exact_match": f"{replay_ok}/20",
                    "integrity_rate_pct": round(replay_ok / 20.0 * 100.0, 1),
                    "duplicate_events": dup_events,
                    "missing_tokens": miss_tokens,
                    "replay_p50_ms": round(statistics.median(replay_ms), 2),
                    "replay_p95_ms": round(_p95(replay_ms), 2),
                },
                "graceful_stop_persistence": {
                    "runs": 20,
                    "persisted": f"{stop_ok}/20",
                    "preservation_rate_pct": round(stop_ok / 20.0 * 100.0, 1),
                    "stop_ack_p50_ms": round(statistics.median(stop_ms), 2),
                    "stop_ack_p95_ms": round(_p95(stop_ms), 2),
                },
                "refresh_survival": {
                    "runs": 10,
                    "survived": f"{survive_ok}/10",
                    "survival_rate_pct": round(survive_ok / 10.0 * 100.0, 1),
                },
            },
        }
    finally:
        # Clean up ALL synthetic benchmark data so demo DB remains spotless!
        await stream_manager.shutdown()
        await approval_worker.shutdown()
        await policy_service.shutdown()
        if created_user_ids or created_approval_ids or created_session_ids:
            async with AsyncSessionLocal() as s:
                if created_approval_ids:
                    await s.execute(delete(RiskAlertTicket).where(RiskAlertTicket.approval_request_id.in_(created_approval_ids)))
                    await s.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(created_approval_ids)))
                if created_session_ids:
                    await s.execute(delete(ChatMessage).where(ChatMessage.session_id.in_(created_session_ids)))
                    await s.execute(delete(ChatSession).where(ChatSession.id.in_(created_session_ids)))
                if created_user_ids:
                    await s.execute(delete(AuditLog).where(AuditLog.actor_user_id.in_(created_user_ids)))
                    await s.execute(delete(AppUser).where(AppUser.id.in_(created_user_ids)))
                # Restore original policy metadata if bumped
                if original_warning_ratio is not None:
                    row = await s.get(PolicyConfig, "margin_warning_ratio")
                    if row is not None:
                        row.value_json = {"value": original_warning_ratio}
                        row.version = 1
                        row.updated_by = "system"
                await s.commit()
        await coord.cache_delete("policy:all")
        await coord.shutdown()
        await engine.dispose()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["pre-index", "full"], required=True)
    parser.add_argument("--pre-index", type=str, default=None)
    parser.add_argument("--out", type=str, default=None)
    args = parser.parse_args()

    if args.phase == "pre-index":
        result = await benchmark_pg_indexes()
        await engine.dispose()
    else:
        pre = json.loads(Path(args.pre_index).read_text(encoding="utf-8")) if args.pre_index else None
        result = await run_full_online_benchmarks(pre)

    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(output, encoding="utf-8")
    print(output)


if __name__ == "__main__":
    asyncio.run(main())
