from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    allowed_client_ids: list[str]

    model_config = ConfigDict(from_attributes=True)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class SessionCreate(BaseModel):
    title: str = "New session"


class SessionOut(BaseModel):
    id: int
    title: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class KnowledgeSearch(BaseModel):
    query: str = Field(min_length=1)
    top_k: int = Field(default=5, ge=1, le=50)
    source_type: Literal["research_report", "regulatory_knowledge", "business_knowledge"] | None = None
    mode: Literal["auto", "hybrid", "bm25"] = "auto"

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "query": "融资融券 维持担保比例 预警线",
                "top_k": 3,
                "source_type": None,
            }
        }
    )


class ChatRequest(BaseModel):
    session_id: int | None = None
    message: str = Field(min_length=1, max_length=20_000)
    retrieval_mode: Literal["auto", "hybrid", "bm25"] = "auto"


class ChatResponse(BaseModel):
    session_id: int
    message_id: int
    answer: str
    evidence: dict[str, Any]
    trace: list[dict[str, Any]]
    usage: dict[str, Any]
    guard_flags: list[dict[str, Any]]
    llm_calls: list[dict[str, Any]] = Field(default_factory=list)
    context_metrics: dict[str, Any] = Field(default_factory=dict)
    trace_edges: list[dict[str, Any]] = Field(default_factory=list)
    status: Literal["completed", "pending_approval"] = "completed"
    pending_approval: dict[str, Any] | None = None


class ApprovalDecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    decision_note: str | None = None
    edited_arguments: dict[str, Any] | None = None


class ApprovalOut(BaseModel):
    id: int
    requester_id: int
    requester_username: str | None = None
    requester_role: str | None = None
    scope: str
    client_id: str | None
    reason: str
    status: str
    thread_id: str | None
    session_id: int | None
    approval_type: str
    tool_name: str
    arguments_json: dict[str, Any]
    summary: str
    approver_id: int | None
    approver_username: str | None = None
    decision_note: str | None
    decided_at: datetime | None
    version: int = 1
    execution_status: str = "idle"
    execution_error: str | None = None
    retry_count: int = 0
    result_message_id: int | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ApprovalDecisionResponse(BaseModel):
    approval: ApprovalOut
    accepted: bool = True
    idempotent_replay: bool = False
    execution_status: str = "queued"
    session_id: int | None = None
    message_id: int | None = None
    answer: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    trace: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)
    guard_flags: list[dict[str, Any]] = Field(default_factory=list)
    llm_calls: list[dict[str, Any]] = Field(default_factory=list)
    context_metrics: dict[str, Any] = Field(default_factory=dict)
    trace_edges: list[dict[str, Any]] = Field(default_factory=list)


MemoryCategory = Literal["preference", "watched_entity", "domain_constraint", "risk_note"]


class MemoryCreate(BaseModel):
    category: MemoryCategory
    content: str = Field(min_length=1, max_length=4000)


class MemoryUpdate(BaseModel):
    category: MemoryCategory | None = None
    content: str | None = Field(default=None, min_length=1, max_length=4000)
    is_active: bool | None = None


class MemoryOut(BaseModel):
    id: int
    user_id: int
    category: MemoryCategory
    content: str
    source_session_id: int | None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RiskAlertTicketOut(BaseModel):
    id: int
    ticket_no: str
    client_id: str
    alert_type: str
    severity: str
    title: str
    detail: str
    created_by_user_id: int
    approval_request_id: int | None
    status: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    metadata_json: dict[str, Any]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


EvalMode = Literal["offline_replay", "live_qwen"]
EvalRunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
EvalLayerValue = Literal["1", "0", "N/A"]
EvalRootCause = Literal["data_trace_layer", "prompt_layer", "rubric_layer", "agent_defect"]


class EvalRubricOut(BaseModel):
    id: str
    version: str
    domain: str
    title: str
    sha256: str
    changelog: list[str]
    content: str


class EvalDatasetOut(BaseModel):
    total: int
    by_domain: dict[str, int]
    cases: list[dict[str, Any]]


class EvalRunCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    version_tag: Literal["v1-baseline", "v2-full-agent"]
    mode: EvalMode = "offline_replay"
    domain_filter: str | None = None
    limit: int | None = Field(default=None, ge=1, le=30)
    concurrency: int | None = Field(default=None, ge=1, le=16)
    async_execution: bool | None = None


class EvalRerunFailedCreate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    concurrency: int = Field(default=4, ge=1, le=16)
    async_execution: bool | None = None


class EvalCaseResultOut(BaseModel):
    id: int
    run_id: int
    case_id: str
    domain: str
    query: str
    query_timestamp: str
    role: str
    agent_answer: str
    expected_route: str
    actual_route: str
    layers_json: dict[str, EvalLayerValue]
    overall_pass: bool | None
    short_circuit_layer: str | None
    red_triggered: bool
    quoted_evidence_json: list[str]
    judge_reason: str
    deterministic_flags_json: list[dict[str, Any]]
    root_cause: EvalRootCause | None
    human_overall_pass: bool | None
    latency_ms: int
    prompt_tokens: int
    cached_tokens: int
    trace_json: list[dict[str, Any]]
    llm_calls_json: list[dict[str, Any]]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class EvalRunOut(BaseModel):
    id: int
    name: str
    version_tag: str
    mode: EvalMode
    domain_filter: str | None
    rubric_version: str
    rubric_sha256: str
    status: EvalRunStatus = "completed"
    total_cases: int
    completed_cases: int = 0
    failed_cases: int = 0
    concurrency: int = 1
    parent_run_id: int | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    evaluable_cases: int
    overall_pass_rate: float
    metrics_json: dict[str, Any]
    funnel_metrics_json: dict[str, Any]
    root_cause_json: dict[str, Any]
    domain_metrics_json: dict[str, Any]
    kappa_json: dict[str, Any]
    avg_latency_ms: float
    total_prompt_tokens: int
    total_cached_tokens: int
    cache_hit_rate: float
    created_by_user_id: int | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class EvalRunDetailOut(EvalRunOut):
    cases: list[EvalCaseResultOut]


class EvalAttributionUpdate(BaseModel):
    human_overall_pass: bool | None = None
    root_cause: EvalRootCause | None = None


class EvalAttributionUpdateOut(BaseModel):
    case: EvalCaseResultOut
    run: EvalRunOut
