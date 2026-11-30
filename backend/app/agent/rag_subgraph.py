"""Bounded retrieve-grade-rewrite specialist graph."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.agent.llm import LLMClient, LLMUsage
from app.core.config import settings
from app.services.knowledge import Evidence, KnowledgeService, RetrievalMode, SearchResponse


class RelevanceGrade(BaseModel):
    sufficient: bool
    reason: str
    suggested_query: str | None = None


class RAGSubgraphResult(BaseModel):
    chunks: list[Evidence]
    attempts: int
    queries_tried: list[str]
    retrieval_mode: Literal["hybrid", "bm25"]
    sufficient: bool
    usage: LLMUsage = Field(default_factory=LLMUsage)
    llm_calls: list[dict[str, Any]] = Field(default_factory=list)


class RAGState(TypedDict, total=False):
    original_query: str
    query: str
    source_type: str | None
    retrieval_mode_requested: RetrievalMode
    retrieval_mode: Literal["hybrid", "bm25"]
    chunks: list[dict[str, Any]]
    attempts: int
    queries_tried: list[str]
    sufficient: bool
    grade_reason: str
    suggested_query: str | None
    usage: dict[str, Any]
    llm_calls: list[dict[str, Any]]


class RAGSubgraph:
    def __init__(self, knowledge: KnowledgeService, llm: LLMClient) -> None:
        self.knowledge = knowledge
        self.llm = llm
        builder = StateGraph(RAGState)
        builder.add_node("retrieve", self._retrieve)
        builder.add_node("grade_relevance", self._grade)
        builder.add_node("rewrite_query", self._rewrite)
        builder.add_edge(START, "retrieve")
        builder.add_edge("retrieve", "grade_relevance")
        builder.add_conditional_edges("grade_relevance", self._after_grade, {"end": END, "rewrite": "rewrite_query"})
        builder.add_edge("rewrite_query", "retrieve")
        self.graph = builder.compile()

    async def _retrieve(self, state: RAGState) -> dict[str, Any]:
        response = await self.knowledge.asearch(
            state["query"],
            top_k=5,
            source_type=state.get("source_type"),
            mode=state.get("retrieval_mode_requested", "auto"),
        )
        return {
            "chunks": [item.model_dump(mode="json") for item in response.results],
            "retrieval_mode": response.mode,
            "attempts": state.get("attempts", 0) + 1,
            "queries_tried": [*state.get("queries_tried", []), state["query"]],
        }

    async def _grade(self, state: RAGState) -> dict[str, Any]:
        excerpts = [
            {"chunk_id": chunk["chunk_id"], "title": chunk["title"], "content": chunk["content"]}
            for chunk in state.get("chunks", [])
        ]
        payload, usage = await self.llm.chat_json(
            [
                {"role": "system", "content": "Judge whether the evidence sufficiently addresses the query. Return JSON with sufficient, reason, suggested_query."},
                {"role": "user", "content": str({"query": state["original_query"], "current_query": state["query"], "evidence": excerpts})},
            ],
            model=settings.qwen_fast_model,
            temperature=0.0,
        )
        grade = RelevanceGrade.model_validate(payload)
        total = LLMUsage.model_validate(state.get("usage", {})) + usage
        attempt = state.get("attempts", 1)
        source_type = state.get("source_type") or "all"
        call = {
            "stage": "rag_grade",
            "stage_label": f"RAG 相关性评估 ({source_type} · 第{attempt}轮)",
            "model": settings.qwen_fast_model,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "cached_tokens": usage.cached_tokens,
            "cache_hit_rate": round(usage.cached_tokens / usage.prompt_tokens, 4) if usage.prompt_tokens else 0.0,
            "latency_ms": usage.latency_ms,
        }
        return {
            "sufficient": grade.sufficient,
            "grade_reason": grade.reason,
            "suggested_query": grade.suggested_query,
            "usage": total.model_dump(),
            "llm_calls": [*state.get("llm_calls", []), call],
        }

    @staticmethod
    def _after_grade(state: RAGState) -> str:
        return "end" if state.get("sufficient", False) or state.get("attempts", 0) >= 2 else "rewrite"

    @staticmethod
    async def _rewrite(state: RAGState) -> dict[str, Any]:
        suggested = (state.get("suggested_query") or "").strip()
        fallback = f"{state['original_query']} {state.get('grade_reason', '')}".strip()
        return {"query": suggested or fallback}

    async def run(
        self,
        query: str,
        *,
        source_type: str | None = None,
        mode: RetrievalMode = "auto",
    ) -> RAGSubgraphResult:
        result = await self.graph.ainvoke({
            "original_query": query,
            "query": query,
            "source_type": source_type,
            "retrieval_mode_requested": mode,
            "attempts": 0,
            "queries_tried": [],
            "usage": LLMUsage().model_dump(),
            "llm_calls": [],
        })
        return RAGSubgraphResult(
            chunks=[Evidence.model_validate(item) for item in result.get("chunks", [])],
            attempts=result.get("attempts", 0),
            queries_tried=result.get("queries_tried", []),
            retrieval_mode=result.get("retrieval_mode", "bm25"),
            sufficient=result.get("sufficient", False),
            usage=LLMUsage.model_validate(result.get("usage", {})),
            llm_calls=result.get("llm_calls", []),
        )
