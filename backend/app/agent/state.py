"""Typed state and structured LLM contracts for the main graph."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field

RefusalReason = Literal["out_of_scope", "privacy_boundary", "prohibited_advice"]


class PlannedTask(BaseModel):
    task_id: str = Field(min_length=1, max_length=100)
    tool_name: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)
    dependencies: list[str] = Field(default_factory=list)


class PlannerOutput(BaseModel):
    extracted_entities: dict[str, Any] = Field(default_factory=dict)
    scope: Literal["in_scope", "out_of_scope", "context_dependent"] | None = None
    refusal_reason: RefusalReason | None = None
    decision: Literal["execute", "clarify", "no_tool"]
    direct_reply: str | None = None
    tasks: list[PlannedTask] = Field(default_factory=list)


class RequestScopeOutput(BaseModel):
    scope: Literal["in_scope", "out_of_scope", "context_dependent"]


class AdviceIntentOutput(BaseModel):
    prohibited_advice: bool


class EvidenceGateOutput(BaseModel):
    decision: Literal["SUFFICIENT", "NEED_REPLAN", "NEED_CLARIFY"]
    reason: str
    missing_evidence: list[str] = Field(default_factory=list)


class AgentState(TypedDict, total=False):
    trace_id: str
    thread_id: str
    session_id: int
    message: str
    retrieval_mode: Literal["auto", "hybrid", "bm25"]
    user: dict[str, Any]
    current_date: str
    stable_context_message: str
    stable_summary_facts: list[str]
    retrieved_history: list[dict[str, Any]]
    recent_turns: list[dict[str, Any]]
    long_term_memories: list[dict[str, Any]]
    context_metrics: dict[str, Any]
    plan: dict[str, Any]
    validated_tasks: list[dict[str, Any]]
    validator_feedback: str | None
    replan_feedback: str | None
    repair_count: int
    replan_count: int
    validation_route: str
    refusal_reason: RefusalReason | None
    advice_intent_checked: bool
    approval_disposition: Literal["pending_approval", "blocked_after_rejection"] | None
    pending_approval_id: int
    approval_context: dict[str, Any]
    interrupted: bool
    interrupt_payload: dict[str, Any]
    task_results: dict[str, dict[str, Any]]
    last_executor_new_tasks: int
    evidence_gate: dict[str, Any]
    evidence_route: str
    evidence_map: dict[str, Any]
    answer: str
    usage: dict[str, Any]
    trace: list[dict[str, Any]]
    trace_edges: list[dict[str, Any]]
    llm_calls: list[dict[str, Any]]
    _last_node: str
    guard_flags: list[dict[str, Any]]
