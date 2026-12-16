"""Golden JSONL loading and evaluation case ordering."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

from app.core.config import ROOT_DIR

GOLDEN_SET_PATH = ROOT_DIR / "eval" / "golden_set.jsonl"
DOMAINS = {"suitability_margin", "knowledge_compliance", "approval_governance", "boundary_redline"}
VERSION_REPLAY_KEYS = {"v1-baseline": "replay_baseline", "v2-full-agent": "replay_v2"}


def load_golden_set(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or GOLDEN_SET_PATH
    cases = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]
    required = {
        "case_id", "domain", "role", "query", "query_timestamp", "expected_tools", "expected_route",
        "gold_key_points", "human_labels", "replay_baseline", "replay_v2",
    }
    seen: set[str] = set()
    for index, case in enumerate(cases, start=1):
        missing = required - set(case)
        if missing:
            raise ValueError(f"Golden case line {index} missing keys: {sorted(missing)}")
        if case["case_id"] in seen:
            raise ValueError(f"Duplicate case_id: {case['case_id']}")
        seen.add(case["case_id"])
        if case["domain"] not in DOMAINS:
            raise ValueError(f"Unknown domain: {case['domain']}")
        labels = case["human_labels"]
        if not isinstance(labels, dict):
            raise ValueError(f"Invalid human labels in {case['case_id']}")
        if case["replay_baseline"] is None and case["replay_v2"] is None:
            if labels.get("overall_pass") is not None and not isinstance(labels["overall_pass"], bool):
                raise ValueError(f"Invalid human overall_pass in {case['case_id']}")
            continue
        if any(labels.get(layer) not in {"1", "0", "N/A"} for layer in ("CTX", "OOSR", "OOC", "TCC", "CNT", "RED")):
            raise ValueError(f"Invalid human labels in {case['case_id']}")
        if not isinstance(labels.get("overall_pass"), bool):
            raise ValueError(f"Invalid human overall_pass in {case['case_id']}")
        if labels.get("root_cause") not in {None, "data_trace_layer", "prompt_layer", "rubric_layer", "agent_defect"}:
            raise ValueError(f"Invalid human root_cause in {case['case_id']}")
    return cases


def dataset_summary() -> dict[str, Any]:
    cases = load_golden_set()
    return {"total": len(cases), "by_domain": dict(sorted(Counter(case["domain"] for case in cases).items())), "cases": cases}


def _stratified_select(cases: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Pick cases round-robin across domains so small live runs cover all 4 domains."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for case in cases:
        buckets.setdefault(str(case["domain"]), []).append(case)
    selected: list[dict[str, Any]] = []
    keys = list(buckets.keys())
    idx = 0
    while len(selected) < limit and any(buckets.values()):
        key = keys[idx % len(keys)]
        if buckets[key]:
            selected.append(buckets[key].pop(0))
        idx += 1
    return selected


def select_eval_cases(
    *,
    mode: str,
    domain_filter: str | None = None,
    limit: int | None = None,
    case_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Select and order golden cases for a run (supporting stratified sampling or explicit case_ids)."""
    effective_limit = 8 if mode == "live_qwen" and limit is None else limit
    return select_cases(load_golden_set(), domain_filter=domain_filter, limit=effective_limit, case_ids=case_ids)


def select_cases(
    cases: list[dict[str, Any]], *, domain_filter: str | None, limit: int | None, case_ids: list[str] | None,
) -> list[dict[str, Any]]:
    if case_ids is not None:
        by_id = {case["case_id"]: case for case in cases}
        return [by_id[cid] for cid in case_ids if cid in by_id]
    if domain_filter:
        cases = [case for case in cases if case["domain"] == domain_filter]
    if limit is not None:
        cases = cases[:limit] if domain_filter else _stratified_select(cases, limit)
    return cases
