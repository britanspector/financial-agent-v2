"""Unit tests for Round 3 planner normalization, loop bounds, projector fidelity, and API error guards."""

from __future__ import annotations

import json
import pytest
import httpx

from app.agent.graph import MAX_TASKS_PER_PLAN, _normalize_planner_payload, _ungrounded_client_ids
from app.agent.llm import LLMUsage, QwenLLMClient, _extract_json
from app.agent.rag_subgraph import RAGSubgraph
from app.eval.projector import project_current_turn
from app.services.knowledge import Evidence, KnowledgeService, SearchResponse
from app.services.market_data import MarketDataService


def test_extract_json_preserves_single_task_array() -> None:
    raw = json.dumps([
        {
            "task_id": "t1",
            "tool_name": "search_regulatory_knowledge",
            "arguments": {"query": "两融维持担保比例"},
            "dependencies": [],
        }
    ])
    parsed = _extract_json(raw)
    assert parsed["decision"] == "execute"
    assert len(parsed["tasks"]) == 1
    assert parsed["tasks"][0]["tool_name"] == "search_regulatory_knowledge"


def test_normalize_planner_payload_recovers_bare_task_dedups_and_caps() -> None:
    bare = {
        "task_id": "t1",
        "tool_name": "get_margin_account",
        "arguments": {"client_id": "syn-user-9999"},
    }
    recovered = _normalize_planner_payload(bare)
    assert recovered["decision"] == "execute"
    assert len(recovered["tasks"]) == 1
    assert recovered["tasks"][0]["tool_name"] == "get_margin_account"

    many_with_dups = {
        "decision": "execute",
        "tasks": [
            {"tool_name": "search_regulatory_knowledge", "arguments": {"query": "A"}},
            {"tool_name": "search_regulatory_knowledge", "arguments": {"query": "A"}},  # duplicate
            *[{"tool_name": "search_business_knowledge", "arguments": {"query": f"Q{i}"}} for i in range(10)],
        ],
    }
    capped = _normalize_planner_payload(many_with_dups)
    assert len(capped["tasks"]) == MAX_TASKS_PER_PLAN
    assert capped["tasks"][0]["arguments"] == {"query": "A"}
    assert capped["tasks"][1]["arguments"] == {"query": "Q0"}


@pytest.mark.asyncio
async def test_rag_subgraph_stops_early_on_duplicate_rewrite() -> None:
    class FakeKnowledge:
        def __init__(self) -> None:
            self.calls = 0

        async def asearch(self, query: str, *, top_k: int = 5, source_type: str | None = None, mode: str = "auto") -> SearchResponse:
            self.calls += 1
            return SearchResponse(
                results=[
                    Evidence(
                        id="doc1::chunk-0000",
                        chunk_id="doc1::chunk-0000",
                        document_id="doc1",
                        source_type=source_type or "regulatory_knowledge",
                        title="规则",
                        content="维持担保比例说明",
                        score=0.8,
                    )
                ],
                mode="hybrid",
                retrieval_details={"low_confidence": False},
            )

    class FakeLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def chat_json(self, messages, *, model: str, temperature: float = 0.0, response_format=None):
            self.calls += 1
            return (
                {"sufficient": False, "reason": "need more", "suggested_query": "两融 规则"},
                LLMUsage(prompt_tokens=10, completion_tokens=10, latency_ms=5),
            )

        async def chat_stream(self, messages, *, model: str, temperature: float = 0.2):
            raise NotImplementedError

    knowledge = FakeKnowledge()
    llm = FakeLLM()
    subgraph = RAGSubgraph(knowledge, llm)  # type: ignore[arg-type]
    result = await subgraph.run("两融   规则", source_type="regulatory_knowledge")
    # Suggested query normalizes to the exact original query -> should stop after 1 attempt!
    assert result.attempts == 1
    assert knowledge.calls == 1
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_market_data_raises_on_tushare_business_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class DummyResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"code": 40203, "msg": "抱歉，您每分钟最多访问该接口50次", "data": None}

    class DummyClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(self, url, json=None):
            return DummyResponse()

    monkeypatch.setattr(httpx, "AsyncClient", DummyClient)
    svc = MarketDataService()
    with pytest.raises(RuntimeError, match="Tushare API business error"):
        await svc.get_market_snapshot("000001.SZ")


@pytest.mark.asyncio
async def test_llm_chat_stream_falls_back_on_429_before_first_token() -> None:
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        if len(seen_models) == 1:
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        stream_body = (
            'data: {"choices":[{"delta":{"content":"你好"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=stream_body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        llm = QwenLLMClient("test-key", base_url="https://example.test/v1", client=client)
        chunks = [c async for c in llm.chat_stream([{"role": "user", "content": "hi"}], model="qwen4-max")]
    assert len(seen_models) == 2
    assert "".join(c.delta for c in chunks) == "你好"


def test_projector_preserves_60_day_extrema_and_latest_date_without_duplication() -> None:
    records = [
        {
            "trade_date": f"2026-05-{day:02d}" if day <= 31 else f"2026-06-{day - 31:02d}",
            "maintenance_margin_ratio": round(1.50 + (day % 10) * 0.05, 4),
            "credit_utilization_rate": round(0.40 + day * 0.003, 4),
            "margin_call_flag": day == 15,
            "forced_liquidation_flag": False,
        }
        for day in range(1, 61)
    ]
    payload = {
        "query": "检查两融 60 日风险",
        "answer": "最新日期 2026-06-29 [E2]",
        "actual_route": "execute",
        "task_results": {
            "t2": {
                "task_id": "t2",
                "tool_name": "get_margin_account",
                "arguments": {"client_id": "syn-user-0001"},
                "status": "success",
                "data": {"client_id": "syn-user-0001", "total": 60, "records": records},
            }
        },
        "evidence_map": {
            "E2": {
                "task_id": "t2",
                "tool_name": "get_margin_account",
                "kind": "tool_result",
                "content": {"client_id": "syn-user-0001", "total": 60, "records": records},
            }
        },
        "trace": [],
    }
    projected = project_current_turn(payload, query_timestamp="2026-11-03T09:30:00+08:00")
    # Tool calls should hold brief summary rather than duplicating all 60 records
    assert "result_summary" in projected["tool_calls"][0]
    assert projected["tool_calls"][0]["result_summary"]["records_count"] == 60
    # Evidence E2 should preserve exact date_range, last_record, extrema, and boolean_counts
    e2_records = projected["evidence"]["E2"]["content"]["records"]
    assert e2_records["total_count"] == 60
    assert e2_records["date_range"] == {"min_date": "2026-05-01", "max_date": "2026-06-29"}
    assert e2_records["last_record"]["trade_date"] == "2026-06-29"
    assert e2_records["numeric_extrema"]["maintenance_margin_ratio"]["min"] == 1.5
    assert e2_records["numeric_extrema"]["maintenance_margin_ratio"]["max"] == 1.95
    assert e2_records["boolean_counts"]["margin_call_flag"] == {"true_count": 1, "false_count": 59}


def test_ungrounded_client_ids_catches_guessed_client_but_allows_shorthand() -> None:
    tasks = [{"tool_name": "get_margin_account", "arguments": {"client_id": "syn-user-0001"}}]
    assert _ungrounded_client_ids(tasks, {"message": "帮我查一下这个客户最新的维持担保比例", "recent_turns": []}) == ["syn-user-0001"]
    assert _ungrounded_client_ids(tasks, {"message": "帮我瞅瞅 0001 最近两融有风险吗", "recent_turns": []}) == []
    assert _ungrounded_client_ids(
        tasks,
        {"message": "他最新持仓怎么样", "recent_turns": [{"role": "user", "content": "查一下 syn-user-0001"}]},
    ) == []

