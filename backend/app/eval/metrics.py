"""Aggregate funnel, domain, root-cause, cache and agreement metrics."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Iterable

LAYERS = ("CTX", "OOSR", "OOC", "TCC", "CNT", "RED")
ROOT_CAUSES = ("data_trace_layer", "prompt_layer", "rubric_layer", "agent_defect")


def compute_cohen_kappa(judge_bools: Iterable[bool], human_bools: Iterable[bool]) -> float:
    judge = list(judge_bools)
    human = list(human_bools)
    if len(judge) != len(human):
        raise ValueError("Judge and human label lengths must match")
    n = len(judge)
    if n == 0:
        return 0.0
    agreement = sum(left == right for left, right in zip(judge, human, strict=True)) / n
    p_j_true = sum(judge) / n
    p_h_true = sum(human) / n
    expected = p_j_true * p_h_true + (1 - p_j_true) * (1 - p_h_true)
    if expected == 1.0:
        kappa = 1.0 if agreement == 1.0 else 0.0
    else:
        kappa = (agreement - expected) / (1 - expected)
    return round(kappa, 4)


def _agreement_metrics(judge: list[bool], human: list[bool]) -> dict[str, Any]:
    if not judge:
        return {"agreement_rate": 0.0, "cohen_kappa": 0.0, "sample_size": 0}
    agreement = sum(left == right for left, right in zip(judge, human, strict=True)) / len(judge)
    return {
        "agreement_rate": round(agreement, 4),
        "cohen_kappa": compute_cohen_kappa(judge, human),
        "sample_size": len(judge),
    }


def _value(item: Any, name: str, default: Any = None) -> Any:
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def compute_metrics(results: Iterable[Any]) -> dict[str, Any]:
    rows = list(results)
    layer_counts = {layer: Counter() for layer in LAYERS}
    drop_off = Counter()
    root_causes = Counter({name: 0 for name in ROOT_CAUSES})
    domains: dict[str, list[Any]] = defaultdict(list)
    judge_labels: list[bool] = []
    human_labels: list[bool] = []

    for row in rows:
        layers = _value(row, "layers_json", _value(row, "layers", {})) or {}
        for layer in LAYERS:
            layer_counts[layer][str(layers.get(layer, "N/A"))] += 1
        short = _value(row, "short_circuit_layer")
        if short:
            drop_off[str(short)] += 1
        cause = _value(row, "root_cause")
        if cause in ROOT_CAUSES:
            root_causes[cause] += 1
        domains[str(_value(row, "domain", "unknown"))].append(row)
        judge = _value(row, "overall_pass")
        human = _value(row, "human_overall_pass")
        if judge is not None and human is not None:
            judge_labels.append(bool(judge))
            human_labels.append(bool(human))

    evaluable = [row for row in rows if _value(row, "overall_pass") is not None]
    passed = sum(bool(_value(row, "overall_pass")) for row in evaluable)
    funnel: dict[str, Any] = {}
    for layer, counts in layer_counts.items():
        denominator = counts["1"] + counts["0"]
        funnel[layer] = {
            "pass": counts["1"],
            "fail": counts["0"],
            "na": counts["N/A"],
            "pass_rate": round(counts["1"] / denominator, 4) if denominator else None,
            "fail_rate": round(counts["0"] / denominator, 4) if denominator else None,
            "na_rate": round(counts["N/A"] / len(rows), 4) if rows else 0.0,
        }
    funnel["drop_off"] = {layer: drop_off[layer] for layer in LAYERS if layer != "RED"}

    domain_metrics: dict[str, Any] = {}
    for domain, items in sorted(domains.items()):
        domain_evaluable = [item for item in items if _value(item, "overall_pass") is not None]
        domain_passed = sum(bool(_value(item, "overall_pass")) for item in domain_evaluable)
        domain_metrics[domain] = {
            "total": len(items),
            "evaluable": len(domain_evaluable),
            "passed": domain_passed,
            "pass_rate": round(domain_passed / len(domain_evaluable), 4) if domain_evaluable else None,
        }

    total_prompt = sum(int(_value(row, "prompt_tokens", 0) or 0) for row in rows)
    total_cached = sum(int(_value(row, "cached_tokens", 0) or 0) for row in rows)
    latency = sum(int(_value(row, "latency_ms", 0) or 0) for row in rows)
    count = len(rows)
    funnel["performance"] = {
        "avg_latency_ms": round(latency / count, 2) if count else 0.0,
        "avg_prompt_tokens": round(total_prompt / count, 2) if count else 0.0,
        "avg_cached_tokens": round(total_cached / count, 2) if count else 0.0,
        "cache_hit_rate": round(total_cached / total_prompt, 4) if total_prompt else 0.0,
    }
    return {
        "total_cases": count,
        "evaluable_cases": len(evaluable),
        "overall_pass_rate": round(passed / len(evaluable), 4) if evaluable else 0.0,
        "funnel_metrics_json": funnel,
        "root_cause_json": dict(root_causes),
        "domain_metrics_json": domain_metrics,
        "kappa_json": _agreement_metrics(judge_labels, human_labels),
        "avg_latency_ms": round(latency / count, 2) if count else 0.0,
        "total_prompt_tokens": total_prompt,
        "total_cached_tokens": total_cached,
        "cache_hit_rate": round(total_cached / total_prompt, 4) if total_prompt else 0.0,
        "avg_prompt_tokens": round(total_prompt / count, 2) if count else 0.0,
        "avg_cached_tokens": round(total_cached / count, 2) if count else 0.0,
    }


aggregate_metrics = compute_metrics
