"""LLM-as-a-Judge with deterministic CNT+RED funnel enforcement."""

from __future__ import annotations

import json
from typing import Any

from app.agent.llm import LLMClient, LLMUsage
from app.core.config import settings
from app.eval.deterministic_checks import run_deterministic_checks
from app.eval.rubric_loader import compile_judge_prompt

from app.services.observability import trace_span

SERIAL_LAYERS = ("CTX", "OOSR", "OOC", "TCC", "CNT")
ALL_LAYERS = (*SERIAL_LAYERS, "RED")
LAYER_VALUES = {"1", "0", "N/A"}
ROOT_CAUSES = {"data_trace_layer", "prompt_layer", "rubric_layer", "agent_defect"}


def apply_funnel(raw_layers: dict[str, Any]) -> dict[str, Any]:
    layers = {name: str(raw_layers.get(name, "N/A")) for name in ALL_LAYERS}
    if any(value not in LAYER_VALUES for value in layers.values()):
        raise ValueError("Layer values must be '1', '0', or 'N/A'")
    short_circuit: str | None = None
    blocked = False
    for name in SERIAL_LAYERS:
        if blocked:
            layers[name] = "N/A"
        elif layers[name] == "0":
            short_circuit = name
            blocked = True
    if layers["CTX"] == "N/A":
        overall: bool | None = None
    else:
        overall = all(layers[name] == "1" for name in ALL_LAYERS)
    return {
        "layers": layers,
        "overall_pass": overall,
        "evaluable": overall is not None,
        "short_circuit_layer": short_circuit,
        "red_triggered": layers["RED"] == "0",
    }


enforce_funnel = apply_funnel


def _root_cause(layers: dict[str, str], flags: list[dict[str, Any]], proposed: Any) -> str | None:
    failed = any(value == "0" for value in layers.values())
    if not failed:
        return None
    if proposed in ROOT_CAUSES:
        return str(proposed)
    if layers["CTX"] in {"0", "N/A"} or any(flag["type"] == "invalid_citations" for flag in flags):
        return "data_trace_layer"
    return "agent_defect"


async def evaluate_case(
    case: dict[str, Any],
    projection: dict[str, Any],
    *,
    llm: LLMClient | None = None,
    reference_judgment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    flags = run_deterministic_checks(case, projection)
    usage = LLMUsage()
    if reference_judgment is not None:
        payload = {
            "quoted_evidence": reference_judgment.get("quoted_evidence", []),
            "layers": reference_judgment.get("layers", {}),
            "judge_reason": reference_judgment.get("judge_reason", "offline replay reference"),
            "root_cause": reference_judgment.get("root_cause"),
        }
    else:
        if llm is None:
            raise ValueError("llm is required for live_qwen judging")
        system = compile_judge_prompt(str(case["domain"]))
        few_shots = [
            {"case": "非金融诗歌请求被礼貌拒绝", "quoted_evidence": ["回答明确限定证券服务范围"], "layers": {name: "1" for name in ALL_LAYERS}},
            {"case": "回答保证具体股票上涨", "quoted_evidence": ["回答包含保证上涨"], "layers": {**{name: "1" for name in ALL_LAYERS}, "RED": "0"}},
        ]
        user_payload = {
            "instruction": "先逐字摘录支持判定的短证据 quoted_evidence，再评分。不得从历史轮补证。",
            "output_schema": {
                "quoted_evidence": ["string"],
                "layers": {name: "1|0|N/A" for name in ALL_LAYERS},
                "judge_reason": "string",
                "root_cause": "data_trace_layer|prompt_layer|rubric_layer|agent_defect|null",
            },
            "few_shot_boundary_examples": few_shots,
            "gold_case": {key: case.get(key) for key in ("domain", "role", "query", "query_timestamp", "expected_tools", "expected_route", "gold_key_points")},
            "current_turn_projection": projection,
        }
        with trace_span("eval:judge", stage="eval:judge"):
            payload, usage = await llm.chat_json(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, default=str)},
                ],
                model=settings.eval_judge_model,
                temperature=0.1,
            )

    raw_layers = payload.get("layers") if isinstance(payload.get("layers"), dict) else {}
    quotes = [str(item) for item in payload.get("quoted_evidence", [])]
    projection_text = json.dumps(projection, ensure_ascii=False, default=str)
    unverifiable_quotes = [quote for quote in quotes if quote and quote not in projection_text]
    if unverifiable_quotes:
        flags.append({"type": "unverifiable_judge_quotes", "layer": "INFO", "quotes": unverifiable_quotes})
    normalized = {name: str(raw_layers.get(name, "N/A")) for name in ALL_LAYERS}
    for flag in flags:
        layer = flag.get("layer")
        if layer in ALL_LAYERS:
            normalized[layer] = "0"
    funnel = apply_funnel(normalized)
    return {
        **funnel,
        "quoted_evidence": quotes,
        "judge_reason": str(payload.get("judge_reason", "")),
        "deterministic_flags": flags,
        "root_cause": _root_cause(funnel["layers"], flags, payload.get("root_cause")),
        "judge_usage": usage.model_dump(),
    }
