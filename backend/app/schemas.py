from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator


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
    trace_id: str | None = None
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


EvalDatasetSource = Literal["golden_file", "trace_curated", "manual"]
EvalDatasetDomain = Literal["suitability_margin", "knowledge_compliance", "approval_governance", "boundary_redline"]
EvalDatasetRole = Literal["advisor", "compliance", "admin"]
DatasetCaseId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
DatasetQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
DatasetTimestamp = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
DatasetRoute = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class EvalDatasetItemCreate(BaseModel):
    case_id: DatasetCaseId
    domain: EvalDatasetDomain
    role: EvalDatasetRole
    query: DatasetQuery
    query_timestamp: DatasetTimestamp
    expected_tools: list[str] = Field(default_factory=list)
    expected_route: DatasetRoute
    gold_key_points: list[str] = Field(default_factory=list)
    human_labels: dict[str, Any] = Field(default_factory=dict)
    source: Literal["trace_curated", "manual"] = "manual"
    source_trace_id: str | None = Field(default=None, max_length=64)
    source_session_id: int | None = None
    notes: str = ""
    is_active: bool = True

    @field_validator("human_labels")
    @classmethod
    def validate_overall_pass(cls, labels: dict[str, Any]) -> dict[str, Any]:
        overall_pass = labels.get("overall_pass")
        if overall_pass is not None and not isinstance(overall_pass, bool):
            raise ValueError("human_labels.overall_pass must be a boolean or null")
        return labels


class EvalDatasetItemUpdate(BaseModel):
    domain: EvalDatasetDomain | None = None
    role: EvalDatasetRole | None = None
    query: DatasetQuery | None = None
    query_timestamp: DatasetTimestamp | None = None
    expected_tools: list[str] | None = None
    expected_route: DatasetRoute | None = None
    gold_key_points: list[str] | None = None
    notes: str | None = None
    is_active: bool | None = None

    @field_validator("*")
    @classmethod
    def reject_null_updates(cls, value):
        if value is None:
            raise ValueError("Omit fields that should keep their current values")
        return value


class EvalDatasetItemOut(EvalDatasetItemCreate):
    source: EvalDatasetSource
    id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    replay_baseline: dict[str, Any] | None = None
    replay_v2: dict[str, Any] | None = None


class EvalDatasetOut(BaseModel):
    total: int
    active_total: int
    by_domain: dict[str, int]
    by_source: dict[str, int]
    cases: list[EvalDatasetItemOut]


class EvalDatasetDraftOut(BaseModel):
    case_id: str
    domain: EvalDatasetDomain
    role: EvalDatasetRole
    query: str
    query_timestamp: str
    expected_tools: list[str]
    expected_route: str
    gold_key_points: list[str]
    source_trace_id: str
    source_session_id: int | None
    observed_answer_preview: str
    already_curated_case_ids: list[str]


class EvalDatasetSyncOut(BaseModel):
    imported: int
    total: int


class PlaygroundMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class PlaygroundModelsOut(BaseModel):
    default_model: str
    models: list[str]


class PlaygroundRunRequest(BaseModel):
    source_trace_id: str | None = Field(default=None, max_length=64)
    source_observation_id: str | None = Field(default=None, max_length=64)
    messages: list[PlaygroundMessage] = Field(min_length=1)
    model: str = Field(min_length=1, max_length=120)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    response_format_mode: Literal["text", "json_object"] = "text"
    allow_fallback: bool = False


class PlaygroundRunOut(BaseModel):
    model_requested: str
    model_used: str
    raw_output: str
    parsed_json: dict[str, Any] | None
    parse_error: str | None
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cache_hit_rate: float
    latency_ms: int
    executed_at: datetime


class EvalRunCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    version_tag: Literal["v1-baseline", "v2-full-agent"]
    mode: EvalMode = "offline_replay"
    domain_filter: str | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
    concurrency: int | None = Field(default=None, ge=1, le=16)
    async_execution: bool | None = None


class EvalRerunFailedCreate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    concurrency: int = Field(default=4, ge=1, le=16)
    async_execution: bool | None = None


class EvalCaseResultOut(BaseModel):
    id: int
    run_id: int
    trace_id: str | None = None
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


class _ObservabilityOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    @field_validator("started_at", "ended_at", "created_at", check_fields=False)
    @classmethod
    def utc_timestamp(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


class _TraceTimestampOut(_ObservabilityOut):
    started_at: datetime
    ended_at: datetime | None


PromptLabel = Literal["production", "staging", "draft", "archived"]
FeedbackRating = Literal["thumbs_up", "thumbs_down"]


class PromptVersionCreate(BaseModel):
    content: str = Field(min_length=1)
    label: PromptLabel = "draft"
    description: str = Field(default="", max_length=255)
    model_config_json: dict[str, Any] = Field(default_factory=dict, alias="model_config")


class PromptPromoteRequest(BaseModel):
    label: PromptLabel = "production"


class PromptTemplateOut(_ObservabilityOut):
    id: int
    name: str
    version: int
    label: PromptLabel
    description: str
    content: str
    sha256: str
    model_config_json: dict[str, Any]
    created_by: str | None
    created_at: datetime


class PromptFamilyOut(BaseModel):
    name: str
    production: PromptTemplateOut | None
    versions: list[PromptTemplateOut]


class TraceScoreCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    value: float | None = Field(default=None, allow_inf_nan=False)
    string_value: str | None = Field(default=None, max_length=64)
    comment: str = ""
    observation_id: str | None = Field(default=None, max_length=64)


class TraceScoreOut(_ObservabilityOut):
    id: int
    trace_id: str | None
    observation_id: str | None
    message_id: int | None
    name: str
    source: Literal["user", "online_eval", "admin"]
    value: float | None
    string_value: str | None
    comment: str
    metadata_json: dict[str, Any]
    created_by_user_id: int | None
    created_by_username: str | None
    created_at: datetime


class MessageFeedbackRequest(BaseModel):
    rating: FeedbackRating
    comment: str = Field(default="", max_length=500)


class AgentTraceOut(_TraceTimestampOut):
    id: int
    trace_id: str
    source: str
    status: str
    name: str
    session_id: int | None
    message_id: int | None
    eval_run_id: int | None
    eval_case_result_id: int | None
    approval_request_id: int | None
    thread_id: str | None
    user_id: int | None
    username: str | None
    user_role: str | None
    input_preview: str
    output_preview: str
    total_latency_ms: int
    llm_latency_ms: int
    llm_call_count: int
    fallback_count: int
    guard_flag_count: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cache_hit_rate: float
    models_used_json: list[str]
    tags_json: list[str]
    prompt_versions_json: dict[str, int] = Field(default_factory=dict)
    metadata_json: dict[str, Any]
    error_message: str | None
    created_at: datetime


class AgentObservationOut(_TraceTimestampOut):
    id: int
    observation_id: str
    trace_id: str
    parent_observation_id: str | None
    obs_type: str
    name: str
    stage: str | None
    level: str
    status: str
    sequence: int
    start_offset_ms: int
    duration_ms: int
    model: str | None
    requested_model: str | None
    is_fallback: bool
    attempt_index: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    input_json: Any = None
    output_json: Any = None
    metadata_json: dict[str, Any]
    error_message: str | None


class AgentTraceDetailOut(AgentTraceOut):
    observations: list[AgentObservationOut]
    scores: list[TraceScoreOut] = Field(default_factory=list)


class TraceListResponse(BaseModel):
    total: int
    items: list[AgentTraceOut]


class TraceDailyOut(BaseModel):
    date: str
    count: int
    error_count: int
    avg_latency_ms: float
    prompt_tokens: int


class TraceSummaryOut(BaseModel):
    total_traces: int
    error_traces: int
    error_rate: float
    fallback_traces: int
    fallback_rate: float
    avg_latency_ms: float
    p50_latency_ms: float
    p95_latency_ms: float
    total_prompt_tokens: int
    total_completion_tokens: int
    total_cached_tokens: int
    cache_hit_rate: float
    feedback_up_count: int = 0
    feedback_down_count: int = 0
    online_red_checked_count: int = 0
    online_red_fail_count: int = 0
    by_source: dict[str, int]
    by_status: dict[str, int]
    by_model: dict[str, int]
    daily_series: list[TraceDailyOut]


class TraceCleanupResponse(BaseModel):
    deleted_traces: int
    deleted_observations: int
    retention_days: int


class EvalRunOut(BaseModel):
    id: int
    name: str
    version_tag: str
    mode: EvalMode

    @field_validator("mode", mode="before")
    @classmethod
    def normalize_legacy_mode(cls, value: Any) -> Any:
        return "live_qwen" if value == "live" else value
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
    prompt_versions_json: dict[str, int] = Field(default_factory=dict)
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
