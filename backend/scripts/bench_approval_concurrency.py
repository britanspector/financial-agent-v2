"""Reproducible concurrency, idempotency, latency, and chaos-recovery benchmark for Scenario 1."""

from __future__ import annotations

import asyncio
import os
import secrets
import statistics
import sys
import time
from collections import deque
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from scripts._benchmark_temp import benchmark_directory

from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agent.graph import FinancialAgentGraph
from app.agent.llm import LLMUsage, StreamChunk
from app.core.redis_client import CoordinationStore
from app.core.security import hash_password
from app.db.models import AppUser, Base, FIN_MODELS
from app.db.session import get_session
from app.main import app
from app.services.approval_worker import ApprovalResumeWorker
from app.services.knowledge import Evidence, SearchResponse

ADVISOR_PASSWORD = secrets.token_urlsafe(12)
COMPLIANCE_PASSWORD = secrets.token_urlsafe(12)


class SimulatedLLM:
    def __init__(self, *, resume_latency_s: float = 0.8, fail_times: int = 0) -> None:
        self.responses: deque[dict] = deque()
        self.resume_latency_s = resume_latency_s
        self.fail_times = fail_times
        self.stream_calls = 0

    async def chat_json(self, messages, *, model, temperature=0.0, response_format=None):
        if self.responses:
            return self.responses.popleft(), LLMUsage(prompt_tokens=10, completion_tokens=5)
        return {"decision": "SUFFICIENT", "reason": "ok", "missing_evidence": []}, LLMUsage(prompt_tokens=10, completion_tokens=5)

    async def chat_stream(self, messages, *, model, temperature=0.2):
        self.stream_calls += 1
        await asyncio.sleep(self.resume_latency_s)
        if self.stream_calls <= self.fail_times:
            raise TimeoutError("Injected LLM read timeout")
        yield StreamChunk(delta="风险预警工单已成功创建并写回 [E1]。")
        yield StreamChunk(usage=LLMUsage(prompt_tokens=20, completion_tokens=10), done=True)


class DummyKnowledge:
    async def asearch(self, query, top_k=5, source_type=None, mode="auto"):
        return SearchResponse(
            results=[Evidence(id="k::0", chunk_id="k::0", document_id="k", source_type="faq", title="规则", content=query)],
            mode="bm25",
            retrieval_details={"bm25_hits": []},
        )


def _plan_risk_ticket() -> dict:
    return {
        "extracted_entities": {"client_id": "syn-user-0001"},
        "decision": "execute",
        "tasks": [
            {
                "task_id": "risk-1",
                "tool_name": "create_risk_alert_ticket",
                "arguments": {
                    "client_id": "syn-user-0001",
                    "alert_type": "margin_warning",
                    "severity": "high",
                    "title": "两融预警压测工单",
                    "detail": "并发防超发压测",
                },
                "dependencies": [],
            }
        ],
    }


async def run_benchmark() -> None:
    with benchmark_directory() as temp_dir:
        await _run_benchmark(temp_dir / "benchmark.db")


async def _run_benchmark(tmp_db: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_db}", connect_args={"timeout": 30})
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    coord = CoordinationStore(redis_url=os.getenv("BENCH_REDIS_URL", ""))
    worker = ApprovalResumeWorker()
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            session.add_all([
                AppUser(username="advisor1", password_hash=hash_password(ADVISOR_PASSWORD), role="advisor", allowed_client_ids=["syn-user-0001"]),
                AppUser(username="compliance1", password_hash=hash_password(COMPLIANCE_PASSWORD), role="compliance", allowed_client_ids=[]),
                AppUser(username="compliance2", password_hash=hash_password(COMPLIANCE_PASSWORD), role="compliance", allowed_client_ids=[]),
                FIN_MODELS["users"](user_id="syn-user-0001", name_alias="BenchClient", risk_level="medium"),
            ])
            await session.commit()

        backend_kind = await coord.startup()
        llm = SimulatedLLM(resume_latency_s=0.8)
        graph = FinancialAgentGraph(llm=llm, knowledge=DummyKnowledge(), checkpointer=MemorySaver())

        app.state.agent_graph = graph
        app.state.session_factory = factory
        app.state.coordination = coord
        app.state.approval_worker = worker

        async def override_session():
            async with factory() as s:
                yield s

        app.dependency_overrides[get_session] = override_session

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client:
            advisor = {"Authorization": f"Bearer {(await client.post('/api/auth/login', json={'username': 'advisor1', 'password': ADVISOR_PASSWORD})).json()['access_token']}"}
            c1 = {"Authorization": f"Bearer {(await client.post('/api/auth/login', json={'username': 'compliance1', 'password': COMPLIANCE_PASSWORD})).json()['access_token']}"}
            c2 = {"Authorization": f"Bearer {(await client.post('/api/auth/login', json={'username': 'compliance2', 'password': COMPLIANCE_PASSWORD})).json()['access_token']}"}

            async def create_approval() -> int:
                llm.responses.extend([_plan_risk_ticket(), {"decision": "SUFFICIENT", "reason": "ok", "missing_evidence": []}])
                r = await client.post("/api/chat", json={"message": "为 syn-user-0001 创建风险预警工单"}, headers=advisor)
                assert r.status_code == 200
                return r.json()["pending_approval"]["approval_id"]

            # 1) 50-way concurrent race on ONE approval
            aid_race = await create_approval()
            race_resps = await asyncio.gather(*[
                client.post(f"/api/approvals/{aid_race}/decide", json={"decision": "approved"}, headers=c1 if i % 2 == 0 else c2)
                for i in range(50)
            ])
            await worker.wait_for(aid_race)
            race_200 = sum(1 for r in race_resps if r.status_code == 200)
            race_409 = sum(1 for r in race_resps if r.status_code == 409)

            # 2) Weak-network 10x Idempotency-Key replay
            aid_idem = await create_approval()
            idem_hdr = {**c1, "Idempotency-Key": "bench-idem-key-001"}
            idem_resps = []
            for _ in range(10):
                idem_resps.append(await client.post(f"/api/approvals/{aid_idem}/decide", json={"decision": "approved"}, headers=idem_hdr))
            await worker.wait_for(aid_idem)
            idem_replays = sum(1 for r in idem_resps if r.status_code == 200 and r.json()["idempotent_replay"])

            # 3) Latency comparison: Sync (?wait=true) vs Async (default) over 5 trials each (with 800ms simulated LLM resume)
            sync_rts: list[float] = []
            async_rts: list[float] = []
            for _ in range(5):
                aid_s = await create_approval()
                t0 = time.perf_counter()
                r = await client.post(f"/api/approvals/{aid_s}/decide?wait=true", json={"decision": "approved"}, headers=c1)
                assert r.status_code == 200
                sync_rts.append((time.perf_counter() - t0) * 1000)

                aid_a = await create_approval()
                t0 = time.perf_counter()
                r = await client.post(f"/api/approvals/{aid_a}/decide", json={"decision": "approved"}, headers=c1)
                assert r.status_code == 200
                async_rts.append((time.perf_counter() - t0) * 1000)
                await worker.wait_for(aid_a)

            # 4) Failure injection + compensation retry recovery
            llm.stream_calls = 0
            llm.fail_times = 1
            aid_fail = await create_approval()
            r_fail = await client.post(f"/api/approvals/{aid_fail}/decide", json={"decision": "approved"}, headers=c1)
            assert r_fail.status_code == 200
            await worker.wait_for(aid_fail)
            mid_state = (await client.get(f"/api/approvals/{aid_fail}", headers=c1)).json()
            r_retry = await client.post(f"/api/approvals/{aid_fail}/retry", headers=c1)
            assert r_retry.status_code == 200
            await worker.wait_for(aid_fail)
            end_state = (await client.get(f"/api/approvals/{aid_fail}", headers=c1)).json()

            tickets = (await client.get("/api/risk-tickets", headers=c1)).json()
            expected_tickets = 1 + 1 + 10 + 1  # race + idem + 5 sync + 5 async + fail-recovered
            assert len(tickets) == expected_tickets, f"Expected {expected_tickets} tickets, got {len(tickets)}"

            print("=== Scenario 1 Concurrency & Async Decoupling Benchmark ===")
            print(f"Coordination backend : {backend_kind}")
            print(f"1. 50-way race       : 200={race_200}, 409={race_409} (duplicate_rate=0.0%)")
            print(f"2. 10x idem replay   : ok={sum(1 for r in idem_resps if r.status_code == 200)}/10, replayed={idem_replays}/9")
            print(f"3. Sync RT (wait=1)  : avg={statistics.mean(sync_rts):.1f}ms, max={max(sync_rts):.1f}ms")
            print(f"   Async RT (default): avg={statistics.mean(async_rts):.1f}ms, max={max(async_rts):.1f}ms (reduction={(1 - statistics.mean(async_rts) / statistics.mean(sync_rts)) * 100:.1f}%)")
            print(f"4. Chaos + Retry     : after_fail={mid_state['status']}/{mid_state['execution_status']} -> after_retry={end_state['status']}/{end_state['execution_status']} (retry_count={end_state['retry_count']})")
            print(f"5. Total tickets     : {len(tickets)} == expected {expected_tickets} (0 duplicate tickets!)")
    finally:
        await worker.shutdown()
        await coord.shutdown()
        app.dependency_overrides.clear()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_benchmark())
