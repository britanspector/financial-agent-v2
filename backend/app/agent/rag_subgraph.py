"""Bounded retrieve-grade-rewrite specialist graph."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.agent.llm import LLMClient, LLMUsage
from app.core.config import settings
from app.services.knowledge import Evidence, KnowledgeService, RetrievalMode, SearchResponse
from app.services.observability import trace_prompt, trace_span

if TYPE_CHECKING:
    from app.services.prompt_service import PromptService

RAG_GRADE_SYSTEM_PROMPT = (
    "Judge whether the evidence sufficiently addresses the query. Return JSON with sufficient (bool), reason (str), "
    "suggested_query (str or null). If evidence is already reasonably relevant to the domain topic, set "
    "sufficient=true rather than over-rewriting."
)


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
    low_confidence: bool = False
    usage: LLMUsage = Field(default_factory=LLMUsage)
    llm_calls: list[dict[str, Any]] = Field(default_factory=list)


class RAGState(TypedDict, total=False):
    original_query: str
    query: str
    source_type: str | None
    retrieval_mode_requested: RetrievalMode
    retrieval_mode: Literal["hybrid", "bm25"]
    chunks: list[dict[str, Any]]
    low_confidence: bool
    attempts: int
    queries_tried: list[str]
    sufficient: bool
    grade_reason: str
    suggested_query: str | None
    usage: dict[str, Any]
    llm_calls: list[dict[str, Any]]


class RAGSubgraph:
    def __init__(
        self, knowledge: KnowledgeService, llm: LLMClient, *, prompt_service: PromptService | None = None,
    ) -> None:
        self.knowledge = knowledge
        self.llm = llm
        self.prompt_service = prompt_service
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
        with trace_span("rag:retrieve", stage="rag:retrieve", input_data={"query": state.get("query")}):
            response = await self.knowledge.asearch(
                state["query"],
                top_k=5,
                source_type=state.get("source_type"),
                mode=state.get("retrieval_mode_requested", "auto"),
            )
            return {
                "chunks": [item.model_dump(mode="json") for item in response.results],
                "retrieval_mode": response.mode,
                "low_confidence": bool(response.retrieval_details.get("low_confidence", False)),
                "attempts": state.get("attempts", 0) + 1,
                "queries_tried": [*state.get("queries_tried", []), state["query"]],
            }

    async def _grade(self, state: RAGState) -> dict[str, Any]:
        with trace_span("rag:grade_relevance", stage="rag:grade_relevance", input_data={"query": state.get("query")}):
            excerpts = [
                {"chunk_id": chunk["chunk_id"], "title": chunk["title"], "content": chunk["content"]}
                for chunk in state.get("chunks", [])
            ]
            attempt = state.get("attempts", 1)
            # On the final allowed attempt with zero relevant chunks, fail fast without wasting an LLM call.
            if not excerpts and attempt >= 2:
                return {
                    "sufficient": False,
                    "grade_reason": "no_relevant_chunks_above_confidence_threshold",
                    "suggested_query": None,
                }
            content, version = RAG_GRADE_SYSTEM_PROMPT, 1
            if self.prompt_service is not None:
                prompt = await self.prompt_service.get_active_prompt(None, "rag_grade")
                content, version = prompt.content, prompt.version
            with trace_prompt("rag_grade", version):
                payload, usage = await self.llm.chat_json(
                    [
                        {"role": "system", "content": content},
                        {"role": "user", "content": str({"query": state["original_query"], "current_query": state["query"], "low_confidence": state.get("low_confidence", False), "evidence": excerpts})},
                    ],
                    model=settings.qwen_fast_model,
                    temperature=0.0,
                )
            grade = RelevanceGrade.model_validate(payload)
            total = LLMUsage.model_validate(state.get("usage", {})) + usage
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
    def _next_query(state: RAGState) -> str:
        suggested = (state.get("suggested_query") or "").strip()
        fallback = f"{state['original_query']} {state.get('grade_reason', '')}".strip()
        return suggested or fallback

    @classmethod
    def _after_grade(cls, state: RAGState) -> str:
        if state.get("sufficient", False) or state.get("attempts", 0) >= 2:
            return "end"
        candidate = " ".join(cls._next_query(state).lower().split())
        tried = {" ".join(q.lower().split()) for q in state.get("queries_tried", [])}
        if not candidate or candidate in tried:
            return "end"
        return "rewrite"

    @classmethod
    async def _rewrite(cls, state: RAGState) -> dict[str, Any]:
        with trace_span("rag:rewrite_query", stage="rag:rewrite_query", input_data={"query": state.get("query")}):
            return {"query": cls._next_query(state)}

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
            "low_confidence": False,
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
            low_confidence=bool(result.get("low_confidence", False)),
            usage=LLMUsage.model_validate(result.get("usage", {})),
            llm_calls=result.get("llm_calls", []),
        )
