"""Privacy-conscious, current-turn-only projection for evaluation."""

from __future__ import annotations

import json
from typing import Any


def _truncate(value: Any, *, max_string: int, max_items: int, depth: int = 0) -> Any:
    if depth > 6:
        return "...(depth truncated)"
    if isinstance(value, str):
        return value if len(value) <= max_string else value[:max_string] + "...(truncated)"
    if isinstance(value, list):
        items = [_truncate(item, max_string=max_string, max_items=max_items, depth=depth + 1) for item in value[:max_items]]
        if len(value) > max_items:
            items.append(f"...({len(value) - max_items} items truncated)")
        return items
    if isinstance(value, dict):
        return {
            str(key): _truncate(item, max_string=max_string, max_items=max_items, depth=depth + 1)
            for key, item in list(value.items())[:max_items]
            if str(key) not in {"stable_context_message", "recent_turns", "retrieved_history", "long_term_memories", "system_prompt", "prompt"}
        }
    return value


def _current_payload(payload: dict[str, Any], turn_id: str | int | None) -> dict[str, Any]:
    turns = payload.get("turns")
    if isinstance(turns, list) and turns:
        if turn_id is not None:
            matches = [turn for turn in turns if isinstance(turn, dict) and str(turn.get("turn_id")) == str(turn_id)]
            return matches[-1] if matches else {}
        return turns[-1] if isinstance(turns[-1], dict) else {}
    return payload


def project_current_turn(
    payload: dict[str, Any],
    *,
    query: str | None = None,
    query_timestamp: str,
    turn_id: str | int | None = None,
    max_string: int = 2000,
    max_items: int = 30,
) -> dict[str, Any]:
    """Project only current-turn observable facts and inject an explicit time anchor."""
    state = _current_payload(payload, turn_id)
    effective_turn = turn_id if turn_id is not None else state.get("turn_id")

    def belongs(item: Any) -> bool:
        if not isinstance(item, dict) or effective_turn is None or "turn_id" not in item:
            return isinstance(item, dict)
        return str(item.get("turn_id")) == str(effective_turn)

    task_results = state.get("task_results", {})
    tool_calls: list[dict[str, Any]] = []
    if isinstance(task_results, dict):
        for item in task_results.values():
            if belongs(item):
                tool_calls.append({
                    "name": item.get("tool_name"),
                    "arguments": item.get("arguments", {}),
                    "status": item.get("status"),
                    "result": item.get("data") if item.get("status") == "success" else None,
                    "error": item.get("error"),
                })
    if not tool_calls and isinstance(state.get("tool_calls"), list):
        tool_calls = [item for item in state["tool_calls"] if belongs(item)]

    trace = [item for item in state.get("trace", []) if belongs(item)] if isinstance(state.get("trace"), list) else []
    raw_evidence = state.get("evidence_map", state.get("evidence", {}))
    all_evidence_ids = sorted(raw_evidence.keys()) if isinstance(raw_evidence, dict) else []
    answer_text = str(state.get("answer", state.get("agent_answer", "")))
    if isinstance(raw_evidence, dict) and len(raw_evidence) > 10:
        import re
        cited = set(re.findall(r"\[(E\d+)\]", answer_text))
        ordered_evidence: dict[str, Any] = {}
        for k in all_evidence_ids:
            if k in cited:
                ordered_evidence[k] = raw_evidence[k]
        for k in all_evidence_ids:
            if k not in ordered_evidence:
                ordered_evidence[k] = raw_evidence[k]
        raw_evidence = ordered_evidence

    projected = {
        "query": query if query is not None else state.get("message", state.get("query", "")),
        "query_timestamp": query_timestamp,
        "answer": answer_text,
        "actual_route": state.get("actual_route"),
        "tool_calls": tool_calls,
        "evidence": raw_evidence,
        "all_evidence_ids": all_evidence_ids,
        "guard_flags": state.get("guard_flags", []),
        "trace": trace,
    }
    compact = _truncate(projected, max_string=max_string, max_items=max_items)
    compact["all_evidence_ids"] = all_evidence_ids
    # A final serialized-size guard prevents a single nested tool blob escaping limits.
    encoded = json.dumps(compact, ensure_ascii=False, default=str)
    if len(encoded) > 36_000:
        compact["evidence"] = _truncate(compact.get("evidence", {}), max_string=600, max_items=16)
        compact["tool_calls"] = _truncate(compact.get("tool_calls", []), max_string=500, max_items=10)
    return compact


project_for_judge = project_current_turn
project_trace = project_current_turn
