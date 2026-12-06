"""Five-layer, token-budgeted conversation context selection."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, OrderedDict
from typing import Any, Literal

import jieba
from pydantic import BaseModel, Field

from app.agent.llm import LLMUsage
from app.agent.memory_store import MemoryStoreService
from app.core.config import settings


class ContextMetrics(BaseModel):
    strategy: str
    budget_tokens: int
    original_history_tokens: int
    selected_history_tokens: int
    compression_ratio: float
    total_history_turns: int
    recent_turns_kept: int
    aged_out_turns: int
    summary_facts_count: int
    summary_cache_hit: bool
    retrieved_history_hits: int
    long_term_memory_count: int
    layer_tokens: dict[str, int] = Field(default_factory=dict)


class ContextSelection(BaseModel):
    long_term_memories: list[dict[str, Any]] = Field(default_factory=list)
    stable_summary_facts: list[str] = Field(default_factory=list)
    retrieved_history: list[dict[str, Any]] = Field(default_factory=list)
    recent_turns: list[dict[str, Any]] = Field(default_factory=list)
    stable_context_message: str = ""
    metrics: ContextMetrics
    summary_llm_call: dict[str, Any] | None = None


def format_stable_context(memory_block: str, summary_facts: list[str]) -> str:
    summary_block = ""
    if summary_facts:
        summary_block = "[Layer 3: Stable session summary]\n" + "\n".join(f"- {fact}" for fact in summary_facts)
    return "\n\n".join(part for part in (memory_block, summary_block) if part)


def estimate_tokens(text: str) -> int:
    """Cheap UTF-8/CJK-aware estimate with no tokenizer or network dependency."""

    if not text:
        return 0
    cjk = len(re.findall(r"[\u3400-\u9fff\uf900-\ufaff]", text))
    ascii_words = re.findall(r"[A-Za-z0-9_]+|[^\x00-\x7f\u3400-\u9fff\uf900-\ufaff\s]", text)
    ascii_tokens = sum(max(1, math.ceil(len(part) / 4)) for part in ascii_words)
    return cjk + ascii_tokens


class ContextManager:
    def __init__(
        self,
        llm: Any | None = None,
        *,
        strategy: Literal["summary_retrieval", "budgeted", "full_history"] | None = None,
        budget_tokens: int | None = None,
        recent_n: int | None = None,
        retrieval_top_k: int | None = None,
        cache_size: int = 128,
    ) -> None:
        self.llm = llm
        self.strategy = strategy or settings.context_strategy
        self.budget_tokens = budget_tokens or settings.context_history_budget_tokens
        self.recent_n = settings.context_recent_n if recent_n is None else recent_n
        self.retrieval_top_k = settings.context_retrieval_top_k if retrieval_top_k is None else retrieval_top_k
        self.cache_size = max(1, cache_size)
        self._summary_cache: OrderedDict[tuple[int, str], list[str]] = OrderedDict()

    async def select_context(
        self,
        session_id: int,
        history: list[dict[str, Any]],
        current_query: str,
        long_term_memories: list[Any] | None = None,
        system_and_tools: str = "",
        budget_tokens: int | None = None,
        strategy: Literal["summary_retrieval", "budgeted", "full_history"] | None = None,
        llm: Any | None = None,
    ) -> ContextSelection:
        selected_strategy = strategy or self.strategy
        budget = max(1, budget_tokens or self.budget_tokens)
        clean_history = [_turn(item) for item in history if str(item.get("content", "")).strip()]
        original_tokens = _turns_tokens(clean_history)
        memories = [_memory_dict(item) for item in (long_term_memories or [])]
        memories.sort(key=lambda item: (str(item.get("category", "")), int(item.get("id", 0) or 0)))

        if selected_strategy == "full_history" or original_tokens <= budget:
            recent = list(clean_history)
            aged: list[dict[str, Any]] = []
        else:
            recent_count = max(0, self.recent_n)
            recent = clean_history[-recent_count:] if recent_count else []
            aged = clean_history[:-recent_count] if recent_count else list(clean_history)

        summary_facts: list[str] = []
        retrieved: list[dict[str, Any]] = []
        summary_cache_hit = False
        summary_llm_call: dict[str, Any] | None = None
        if original_tokens > budget and aged and selected_strategy == "summary_retrieval":
            cache_key = (session_id, _history_hash(aged))
            cached = self._summary_cache.get(cache_key)
            if cached is not None:
                summary_cache_hit = True
                summary_facts = list(cached)
                self._summary_cache.move_to_end(cache_key)
            else:
                summary_facts, summary_llm_call = await self._summarize(aged, llm or self.llm)
                self._summary_cache[cache_key] = list(summary_facts)
                self._summary_cache.move_to_end(cache_key)
                while len(self._summary_cache) > self.cache_size:
                    self._summary_cache.popitem(last=False)
            retrieved = _bm25_retrieve(
                current_query,
                aged,
                recent,
                top_k=min(3, max(0, self.retrieval_top_k)),
            )

        summary_facts, retrieved, recent = _apply_budget(
            summary_facts,
            retrieved,
            recent,
            budget=budget,
            current_query=current_query,
        )
        memory_block = MemoryStoreService.format_stable_memory_block(memories)
        summary_text = "\n".join(summary_facts)
        retrieved_text = _turns_text(retrieved)
        recent_text = _turns_text(recent)
        selected_tokens = estimate_tokens(summary_text) + estimate_tokens(retrieved_text) + estimate_tokens(recent_text)
        layer_tokens = {
            "system_and_tools": estimate_tokens(system_and_tools),
            "long_term_memory": estimate_tokens(memory_block),
            "stable_summary": estimate_tokens(summary_text),
            "retrieved_history": estimate_tokens(retrieved_text),
            "recent_turns": estimate_tokens(recent_text),
        }
        ratio = 1.0 if original_tokens == 0 else round(selected_tokens / original_tokens, 4)
        metrics = ContextMetrics(
            strategy=selected_strategy,
            budget_tokens=budget,
            original_history_tokens=original_tokens,
            selected_history_tokens=selected_tokens,
            compression_ratio=ratio,
            total_history_turns=len(clean_history),
            recent_turns_kept=len(recent),
            aged_out_turns=len(aged),
            summary_facts_count=len(summary_facts),
            summary_cache_hit=summary_cache_hit,
            retrieved_history_hits=len(retrieved),
            long_term_memory_count=len(memories),
            layer_tokens=layer_tokens,
        )
        return ContextSelection(
            long_term_memories=memories,
            stable_summary_facts=summary_facts,
            retrieved_history=retrieved,
            recent_turns=recent,
            stable_context_message=format_stable_context(memory_block, summary_facts),
            metrics=metrics,
            summary_llm_call=summary_llm_call,
        )

    async def select(self, **kwargs: Any) -> ContextSelection:
        return await self.select_context(**kwargs)

    async def build_context(self, **kwargs: Any) -> ContextSelection:
        return await self.select_context(**kwargs)

    async def build(self, **kwargs: Any) -> ContextSelection:
        return await self.select_context(**kwargs)

    async def _summarize(self, aged: list[dict[str, Any]], llm: Any | None) -> tuple[list[str], dict[str, Any] | None]:
        if llm is not None:
            try:
                payload, usage = await llm.chat_json(
                    [
                        {
                            "role": "system",
                            "content": "Summarize durable entities, user constraints, decisions, and unresolved needs as concise facts. Return JSON {facts:[string]}; maximum 8.",
                        },
                        {"role": "user", "content": json.dumps(aged, ensure_ascii=False, default=str)},
                    ],
                    model=settings.qwen_fast_model,
                    temperature=0.0,
                )
                facts = payload.get("facts", payload.get("summary_facts", [])) if isinstance(payload, dict) else []
                if isinstance(facts, list):
                    clean = [str(item).strip() for item in facts if str(item).strip()][:8]
                    if clean:
                        return clean, _telemetry("context_summary", "上下文稳定摘要", settings.qwen_fast_model, usage)
            except Exception:
                pass
        return _fallback_summary(aged), None


def _turn(item: dict[str, Any]) -> dict[str, Any]:
    result = {"role": str(item.get("role", "user")), "content": str(item.get("content", ""))}
    if item.get("id") is not None:
        result["id"] = item["id"]
    return result


def _memory_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    return {
        "id": item.id,
        "category": item.category,
        "content": item.content,
        "source_session_id": item.source_session_id,
    }


def _turns_text(turns: list[dict[str, Any]]) -> str:
    return "\n".join(f"{item.get('role', 'user')}: {item.get('content', '')}" for item in turns)


def _turns_tokens(turns: list[dict[str, Any]]) -> int:
    return estimate_tokens(_turns_text(turns))


def _history_hash(turns: list[dict[str, Any]]) -> str:
    payload = json.dumps(turns, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in jieba.lcut_for_search(text, HMM=False) if token.strip()]


def _bm25_retrieve(
    query: str,
    aged: list[dict[str, Any]],
    recent: list[dict[str, Any]],
    *,
    top_k: int,
) -> list[dict[str, Any]]:
    if not query.strip() or not aged or top_k <= 0:
        return []
    documents = [_tokens(str(item.get("content", ""))) for item in aged]
    query_tokens = set(_tokens(query))
    if not query_tokens:
        return []
    document_frequency = Counter(token for token in query_tokens for doc in documents if token in doc)
    average_length = sum(len(doc) for doc in documents) / max(1, len(documents))
    recent_keys = {(item.get("role"), item.get("content")) for item in recent}
    scores: list[tuple[float, int, dict[str, Any]]] = []
    for index, (turn, tokens) in enumerate(zip(aged, documents, strict=True)):
        if (turn.get("role"), turn.get("content")) in recent_keys or not tokens:
            continue
        frequencies = Counter(tokens)
        score = 0.0
        for token in query_tokens:
            df = document_frequency[token]
            if not df:
                continue
            tf = frequencies[token]
            idf = math.log(1 + (len(documents) - df + 0.5) / (df + 0.5))
            denominator = tf + 1.5 * (1 - 0.75 + 0.75 * len(tokens) / max(1.0, average_length))
            score += idf * tf * 2.5 / denominator
        if score > 0.15:
            scores.append((score, index, turn))
    scores.sort(key=lambda item: (-item[0], item[1]))
    return [{**turn, "relevance_score": round(score, 4)} for score, _, turn in scores[:top_k]]


def _fallback_summary(turns: list[dict[str, Any]]) -> list[str]:
    facts: list[str] = []
    patterns = (
        r"(?:prefer|preference|偏好|喜欢|关注|watch)[^。.!?\n]{0,100}",
        r"(?:must|cannot|constraint|要求|必须|不能|不接受)[^。.!?\n]{0,100}",
        r"(?:risk|风险|止损|drawdown)[^。.!?\n]{0,100}",
        r"(?:[A-Z]{1,6}|\d{6}(?:\.[A-Z]{2})?)[^。.!?\n]{0,80}",
    )
    for turn in turns:
        content = str(turn.get("content", "")).strip()
        for pattern in patterns:
            for match in re.findall(pattern, content, re.IGNORECASE):
                value = re.sub(r"\s+", " ", match).strip(" -:：")
                if value and value.casefold() not in {item.casefold() for item in facts}:
                    facts.append(value)
                    if len(facts) >= 8:
                        return facts
    if not facts:
        for turn in turns[-3:]:
            content = re.sub(r"\s+", " ", str(turn.get("content", ""))).strip()
            if content:
                facts.append(f"{turn.get('role', 'user')}: {content[:160]}")
    return facts[:8]


def _apply_budget(
    facts: list[str],
    retrieved: list[dict[str, Any]],
    recent: list[dict[str, Any]],
    *,
    budget: int,
    current_query: str,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    facts = list(facts)
    retrieved = list(retrieved)
    recent = list(recent)

    def total() -> int:
        return estimate_tokens("\n".join(facts)) + _turns_tokens(retrieved) + _turns_tokens(recent)

    def is_current(turn: dict[str, Any]) -> bool:
        return turn.get("role") == "user" and str(turn.get("content", "")).strip() == current_query.strip()

    while total() > budget and facts:
        facts.pop()
    while total() > budget and retrieved:
        retrieved.pop()
    while total() > budget and recent:
        removable = next((index for index, turn in enumerate(recent) if not is_current(turn)), None)
        if removable is None:
            break
        recent.pop(removable)
    return facts, retrieved, recent


def _telemetry(stage: str, label: str, model: str, usage: LLMUsage | dict[str, Any]) -> dict[str, Any]:
    parsed = usage if isinstance(usage, LLMUsage) else LLMUsage.model_validate(usage)
    rate = parsed.cached_tokens / parsed.prompt_tokens if parsed.prompt_tokens else 0.0
    return {
        "stage": stage,
        "stage_label": label,
        "model": model,
        "prompt_tokens": parsed.prompt_tokens,
        "completion_tokens": parsed.completion_tokens,
        "cached_tokens": parsed.cached_tokens,
        "cache_hit_rate": round(rate, 4),
        "latency_ms": parsed.latency_ms,
    }
