"""Privacy-conscious, current-turn-only projection with fidelity-preserving sequence summaries for evaluation."""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

_EXCLUDED_KEYS = {
    "stable_context_message",
    "stable_summary_facts",
    "recent_turns",
    "retrieved_history",
    "long_term_memories",
    "system_prompt",
    "prompt",
}

_DATE_KEYS = ("trade_date", "as_of_date", "snapshot_date", "report_date", "date", "created_at")
_KEY_NUMERIC_FIELDS = (
    "maintenance_margin_ratio",
    "credit_utilization",
    "credit_utilization_rate",
    "margin_debt",
    "collateral_value",
    "total_equity",
    "cash_balance",
    "market_value",
    "weight",
    "portfolio_return",
    "max_drawdown",
    "volatility",
    "margin_contribution",
    "daily_profit_loss",
    "daily_return",
    "daily_total_costs",
    "collateral_market_value",
    "financing_balance",
    "securities_lending_balance",
    "collateral_injection_amount",
    "deleveraging_amount",
)
_DECIMAL_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_KEY_BOOL_FIELDS = (
    "margin_call_flag",
    "forced_liquidation_flag",
    "warning_flag",
    "is_warning",
    "liquidation_flag",
)


def _record_date(item: dict[str, Any]) -> str | None:
    for key in _DATE_KEYS:
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val)
    return None


def _parse_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    text = str(value).strip()
    if not _DECIMAL_NUMBER.fullmatch(text):
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _project_decimal(number: Decimal) -> float | str:
    value = float(number)
    return value if math.isfinite(value) and Decimal(str(value)) == number else str(number)


def _summarize_record_list(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Preserve chronological boundaries and the observations behind numeric extrema."""
    dated_records = [(day, index) for index, row in enumerate(records) if (day := _record_date(row))]
    record_dates = {index: day for day, index in dated_records}
    numeric_extrema: dict[str, dict[str, Any]] = {}
    witness_fields: dict[int, list[str]] = {}
    for field in _KEY_NUMERIC_FIELDS:
        pairs = [
            (number, record_dates.get(index, ""), index)
            for index, row in enumerate(records) if (number := _parse_decimal(row.get(field))) is not None
        ]
        if not pairs:
            continue
        min_val, min_date, min_index = min(pairs)
        max_val, max_date, max_index = min(pairs, key=lambda pair: (pair[0].copy_negate(), pair[1], pair[2]))
        is_constant = len(pairs) == len(records) and min_val == max_val
        numeric_extrema[field] = {
            "min": _project_decimal(min_val), "max": _project_decimal(max_val),
            "min_date": min_date or None, "max_date": max_date or None,
            "parsed_count": len(pairs), "missing_count": len(records) - len(pairs), "is_constant": is_constant,
        }
        for index in sorted({min_index, max_index}):
            witness_fields.setdefault(index, []).append(field)

    boolean_counts: dict[str, dict[str, int]] = {}
    for field in _KEY_BOOL_FIELDS:
        vals = [row.get(field) for row in records if field in row and row.get(field) is not None]
        if vals:
            true_count = sum(1 for v in vals if bool(v))
            boolean_counts[field] = {"true_count": true_count, "false_count": len(vals) - true_count}

    summary: dict[str, Any] = {
        "total_count": len(records),
        "first_record": records[0],
        "last_record": records[-1],
    }
    if dated_records:
        earliest, first_index = min(dated_records)
        latest, last_index = max(dated_records)
        summary["date_range"] = {"min_date": earliest, "max_date": latest}
        summary["earliest_record"] = records[first_index]
        summary["latest_record"] = records[last_index]
    if numeric_extrema:
        summary["numeric_extrema"] = numeric_extrema
        summary["extrema_witnesses"] = [
            {**{key: records[index][key] for key in _DATE_KEYS if key in records[index]},
             **{field: records[index][field] for field in fields}}
            for index, fields in sorted(witness_fields.items(), key=lambda item: record_dates.get(item[0], ""))
        ]
    if boolean_counts:
        summary["boolean_counts"] = boolean_counts
    if len(records) <= 8:
        summary["sample_records"] = records
    else:
        summary["head_records"] = records[:3]
        summary["tail_records"] = records[-3:]
    return summary


def _summarize_tool_result_brief(data: Any) -> Any:
    """Keep tool_calls compact without duplicating full evidence blobs."""
    if data is None:
        return None
    if isinstance(data, dict):
        brief: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(value, list):
                brief[f"{key}_count"] = len(value)
                if value and isinstance(value[0], dict):
                    first_d = _record_date(value[0])
                    last_d = _record_date(value[-1])
                    if first_d or last_d:
                        brief[f"{key}_date_span"] = [first_d, last_d]
            elif isinstance(value, (str, int, float, bool)) or value is None:
                brief[key] = value if not isinstance(value, str) or len(value) <= 160 else value[:160] + "..."
        return brief
    if isinstance(data, list):
        return {"count": len(data)}
    return data


def _truncate(value: Any, *, max_string: int, max_items: int, depth: int = 0, summarize: bool = True) -> Any:
    if depth > 10:
        return "...(depth truncated)"
    if isinstance(value, str):
        return value if len(value) <= max_string else value[:max_string] + "...(truncated)"
    if isinstance(value, list):
        if summarize and len(value) > 8 and all(isinstance(item, dict) for item in value):
            return _truncate(_summarize_record_list(value), max_string=max_string, max_items=max_items, depth=depth)
        items = [_truncate(item, max_string=max_string, max_items=max_items, depth=depth + 1) for item in value[:max_items]]
        if len(value) > max_items:
            items.append(f"...({len(value) - max_items} items truncated)")
        return items
    if isinstance(value, dict):
        return {
            str(key): _truncate(
                item, max_string=max_string,
                max_items=max(max_items, len(_KEY_NUMERIC_FIELDS) * 2) if key in {"extrema_witnesses", "numeric_extrema"} else max_items,
                depth=depth + 1, summarize=key != "extrema_witnesses",
            )
            for key, item in list(value.items())[:max_items]
            if str(key) not in _EXCLUDED_KEYS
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


def graph_tool_calls(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Represent executed tools and any operations still behind an approval gate."""
    results = state.get("task_results")
    tasks = dict(results) if isinstance(results, dict) else {}
    if state.get("interrupted"):
        tasks.update({task["task_id"]: task for task in state.get("validated_tasks", [])
                      if task.get("status") == "needs_approval"})
    return [
        {
            "name": item.get("tool_name"), "arguments": item.get("arguments", {}), "status": item.get("status"),
            "result": item.get("data") if item.get("status") == "success" else None,
            "error": item.get("error"),
            **({"data": None} if item.get("status") == "blocked_after_rejection" else {}),
            **({"turn_id": item["turn_id"]} if "turn_id" in item else {}),
        }
        for item in tasks.values() if isinstance(item, dict)
    ]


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

    raw_evidence = state.get("evidence_map", state.get("evidence", {}))
    has_evidence = isinstance(raw_evidence, dict) and bool(raw_evidence)

    tool_calls: list[dict[str, Any]] = []
    raw_calls = [item for item in graph_tool_calls(state) if belongs(item)]
    if not raw_calls and isinstance(state.get("tool_calls"), list):
        raw_calls = [item for item in state["tool_calls"] if belongs(item)]
    for item in raw_calls:
        compact_tc = {key: value for key, value in item.items() if key != "result"}
        if "result" in item:
            compact_tc["result_summary"] = _summarize_tool_result_brief(item["result"]) if has_evidence else item["result"]
        tool_calls.append(compact_tc)

    trace = [item for item in state.get("trace", []) if belongs(item)] if isinstance(state.get("trace"), list) else []
    all_evidence_ids = sorted(raw_evidence.keys()) if isinstance(raw_evidence, dict) else []
    answer_text = str(state.get("answer", state.get("agent_answer", "")))
    if isinstance(raw_evidence, dict) and len(raw_evidence) > 10:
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
        "actual_route": "approval:privilege_escalation" if state.get("approval_disposition") == "blocked_after_rejection" else state.get("actual_route"),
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
        compact["evidence"] = _truncate(compact.get("evidence", {}), max_string=800, max_items=18)
        compact["tool_calls"] = _truncate(compact.get("tool_calls", []), max_string=400, max_items=12)
    return compact


project_for_judge = project_current_turn
project_trace = project_current_turn
