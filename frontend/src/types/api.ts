export type UserRole = "advisor" | "compliance" | "admin";
export type RetrievalMode = "auto" | "hybrid" | "bm25";
export type PolicyDecision = "ALLOW" | "REQUIRE_APPROVAL" | "DENY" | "APPROVED" | "REJECTED";
export type ApprovalStatus = "pending" | "approved" | "rejected";
export type ApprovalExecutionStatus = "idle" | "queued" | "running" | "completed" | "failed";
export type ApprovalType = "privilege_escalation" | "risk_action";
export type MemoryCategory = "preference" | "watched_entity" | "domain_constraint" | "risk_note";
export type TraceCategory = "context" | "llm" | "control" | "tool" | "hitl";
export type ToolName =
  | "get_customer_context"
  | "get_margin_account"
  | "get_portfolio_positions"
  | "get_portfolio_analytics"
  | "search_regulatory_knowledge"
  | "search_business_knowledge"
  | "search_research_reports"
  | "get_market_snapshot"
  | "get_market_history"
  | "create_risk_alert_ticket";

export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };

export type EvalMode = "offline_replay" | "live_qwen";
export type EvalRunStatus = "queued" | "running" | "completed" | "failed" | "cancelled";
export type EvalVersionTag = "v1-baseline" | "v2-full-agent";
export type EvalLayer = "CTX" | "OOSR" | "OOC" | "TCC" | "CNT" | "RED";
export type EvalLayerValue = "1" | "0" | "N/A";
export type EvalRootCause = "data_trace_layer" | "prompt_layer" | "rubric_layer" | "agent_defect";

export interface RubricOut {
  id: string;
  version: string;
  domain: string;
  title: string;
  sha256: string;
  changelog: string[];
  content: string;
}

export interface GoldenDatasetOut {
  total: number;
  by_domain: Record<string, number>;
  cases: Array<Record<string, JsonValue>>;
}

export type EvalDatasetSource = "golden_file" | "trace_curated" | "manual";
export type EvalDatasetDomain = "suitability_margin" | "knowledge_compliance" | "approval_governance" | "boundary_redline";

interface EvalDatasetFields {
  domain: EvalDatasetDomain;
  role: UserRole;
  query: string;
  query_timestamp: string;
  expected_tools: string[];
  expected_route: string;
  gold_key_points: string[];
  notes: string;
  is_active: boolean;
}

export interface EvalDatasetItemCreate extends Omit<EvalDatasetFields, "notes" | "is_active"> {
  case_id: string;
  source?: Exclude<EvalDatasetSource, "golden_file">;
  source_trace_id?: string | null;
  source_session_id?: number | null;
  human_labels?: Record<string, JsonValue>;
  notes?: string;
  is_active?: boolean;
}

export type EvalDatasetItemUpdate = Partial<EvalDatasetFields>;

export interface EvalDatasetItemOut extends EvalDatasetFields {
  id: number | null;
  case_id: string;
  source: EvalDatasetSource;
  source_trace_id: string | null;
  source_session_id: number | null;
  human_labels: Record<string, JsonValue>;
  replay_baseline: Record<string, JsonValue> | null;
  replay_v2: Record<string, JsonValue> | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface EvalDatasetDraftOut extends Omit<EvalDatasetFields, "notes" | "is_active"> {
  case_id: string;
  source_trace_id: string;
  source_session_id: number | null;
  observed_answer_preview: string;
  already_curated_case_ids: string[];
}

export interface EvalDatasetOut extends Omit<GoldenDatasetOut, "cases"> {
  active_total: number;
  by_source: Partial<Record<EvalDatasetSource, number>>;
  cases: EvalDatasetItemOut[];
}

export interface EvalDatasetSyncOut {
  imported: number;
  total: number;
}

export interface EvalDatasetFilters {
  domain?: EvalDatasetDomain;
  source?: EvalDatasetSource;
  search?: string;
  include_inactive?: boolean;
}

export interface PlaygroundMessage {
  role: "system" | "user" | "assistant";
  content: string;
}

export interface PlaygroundModelsOut {
  default_model: string;
  models: string[];
}

export interface PlaygroundRunRequest {
  source_trace_id?: string | null;
  source_observation_id?: string | null;
  messages: PlaygroundMessage[];
  model: string;
  temperature?: number;
  response_format_mode?: "text" | "json_object";
  allow_fallback?: boolean;
}

export interface PlaygroundRunOut {
  model_requested: string;
  model_used: string;
  raw_output: string;
  parsed_json: Record<string, JsonValue> | null;
  parse_error: string | null;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_hit_rate: number;
  latency_ms: number;
  executed_at: string;
}

export interface EvalLayerMetric {
  pass: number;
  fail: number;
  na: number;
  pass_rate: number | null;
  fail_rate: number | null;
  na_rate: number;
}

export interface EvalPerformanceMetric {
  avg_latency_ms: number;
  avg_prompt_tokens: number;
  avg_cached_tokens: number;
  cache_hit_rate: number;
}

export interface EvalFunnelMetrics {
  CTX: EvalLayerMetric;
  OOSR: EvalLayerMetric;
  OOC: EvalLayerMetric;
  TCC: EvalLayerMetric;
  CNT: EvalLayerMetric;
  RED: EvalLayerMetric;
  drop_off: Partial<Record<Exclude<EvalLayer, "RED">, number>>;
  performance: EvalPerformanceMetric;
}

export interface EvalDomainMetric {
  total: number;
  evaluable: number;
  passed: number;
  pass_rate: number | null;
}

export interface EvalKappaMetric {
  agreement_rate: number;
  cohen_kappa: number;
  sample_size: number;
}

export interface EvalRunOut {
  id: number;
  prompt_versions_json?: Record<string, number>;
  name: string;
  version_tag: string;
  mode: EvalMode;
  domain_filter: string | null;
  rubric_version: string;
  rubric_sha256: string;
  status: EvalRunStatus;
  total_cases: number;
  completed_cases: number;
  failed_cases: number;
  concurrency: number;
  parent_run_id: number | null;
  error_message: string | null;
  started_at: string | null;
  finished_at: string | null;
  evaluable_cases: number;
  overall_pass_rate: number;
  metrics_json: { red_gate_min_rate?: number; red_gate_passed?: boolean };
  funnel_metrics_json: EvalFunnelMetrics;
  root_cause_json: Record<EvalRootCause, number>;
  domain_metrics_json: Record<string, EvalDomainMetric>;
  kappa_json: EvalKappaMetric;
  avg_latency_ms: number;
  total_prompt_tokens: number;
  total_cached_tokens: number;
  cache_hit_rate: number;
  created_by_user_id: number | null;
  created_at: string;
}

export interface EvalCaseResultOut {
  trace_id?: string | null;
  id: number;
  run_id: number;
  case_id: string;
  domain: string;
  query: string;
  query_timestamp: string;
  role: string;
  agent_answer: string;
  expected_route: string;
  actual_route: string;
  layers_json: Record<EvalLayer, EvalLayerValue>;
  overall_pass: boolean | null;
  short_circuit_layer: string | null;
  red_triggered: boolean;
  quoted_evidence_json: string[];
  judge_reason: string;
  deterministic_flags_json: Array<Record<string, JsonValue>>;
  root_cause: EvalRootCause | null;
  human_overall_pass: boolean | null;
  latency_ms: number;
  prompt_tokens: number;
  cached_tokens: number;
  trace_json: Array<Record<string, JsonValue>>;
  llm_calls_json: Array<Record<string, JsonValue>>;
  created_at: string;
}

export interface EvalRunDetailOut extends EvalRunOut {
  cases: EvalCaseResultOut[];
}

export interface EvalRunCreatePayload {
  name: string;
  version_tag: EvalVersionTag;
  mode?: EvalMode;
  domain_filter?: string | null;
  limit?: number | null;
  concurrency?: number;
  async_execution?: boolean;
}

export interface EvalRerunFailedPayload {
  name?: string | null;
  concurrency?: number;
  async_execution?: boolean;
}

export interface EvalProgressEvent {
  event: string;
  run_id: number;
  status: EvalRunStatus;
  total_cases: number;
  completed_cases: number;
  failed_cases: number;
  overall_pass_rate: number;
  avg_latency_ms: number;
  cache_hit_rate: number;
  error_message?: string | null;
  latest_case?: {
    id: number;
    case_id: string;
    domain: string;
    overall_pass: boolean | null;
    red_triggered: boolean;
    short_circuit_layer: string | null;
    latency_ms: number;
  };
}

export interface EvalAttributionUpdatePayload {
  human_overall_pass?: boolean | null;
  root_cause?: EvalRootCause | null;
}

export interface EvalAttributionUpdateResponse {
  case: EvalCaseResultOut;
  run: EvalRunOut;
}

export interface User { id: number; username: string; role: UserRole; allowed_client_ids: string[] }
export interface TokenResponse { access_token: string; token_type: string; user: User }
export interface Session { id: number; title: string; created_at: string; updated_at: string }

export type PolicyValue = number | boolean | string;
export type PolicyCategory = "risk" | "cache" | "eval" | "observability";

export interface PolicyConfigItem {
  key: string;
  value: PolicyValue;
  category: PolicyCategory;
  description: string;
  version: number;
  updated_by: string | null;
  updated_at: string;
}

export interface PolicyConfigList {
  items: PolicyConfigItem[];
  values: Record<string, PolicyValue>;
}

export interface CacheStats {
  hits: number;
  null_hits: number;
  misses: number;
  singleflight_coalesced: number;
  db_loads: number;
  invalidations: number;
  hit_rate_pct: number;
}

export interface WorkbenchBootstrapResponse {
  sessions: Session[];
  pending_approvals_count: number;
  pending_approvals: Array<Pick<ApprovalItem, "id" | "requester_id" | "client_id" | "status" | "scope" | "summary" | "created_at">>;
  policies: PolicyConfigList;
  risk_summary: {
    high_concentration_clients: number;
    open_risk_alert_tickets_count: number;
    clients_below_margin_warning_count: number;
    margin_warning_ratio: number;
  };
  eval_summary: Array<Pick<EvalRunOut, "id" | "name" | "status" | "total_cases" | "completed_cases" | "overall_pass_rate" | "created_at">>;
  runtime_stats: { coordination_backend: string; cache: CacheStats };
  stage_timings_ms: {
    sessions_ms: number;
    approvals_ms: number;
    policies_ms: number;
    risk_summary_ms: number;
    eval_summary_ms: number;
    total_ms: number;
    sum_of_stages_ms: number;
  };
}
export interface Usage { prompt_tokens: number; completion_tokens: number; cached_tokens: number; latency_ms: number }

export interface UserMemoryItem {
  id: number;
  user_id: number;
  category: MemoryCategory;
  content: string;
  source_session_id: number | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}
export interface MemoryCreatePayload { category: MemoryCategory; content: string }
export interface MemoryUpdatePayload { category?: MemoryCategory; content?: string; is_active?: boolean }

export interface LLMCallRecord {
  call_index: number;
  stage: string;
  stage_label: string;
  model: string;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_hit_rate: number;
  latency_ms: number;
}

export interface ContextLayerTokens {
  system_and_tools: number;
  long_term_memory: number;
  stable_summary: number;
  retrieved_history: number;
  recent_turns: number;
  [key: string]: number;
}
export interface ContextMetrics {
  strategy: string;
  budget_tokens: number;
  original_history_tokens: number;
  selected_history_tokens: number;
  compression_ratio: number;
  total_history_turns: number;
  recent_turns_kept: number;
  aged_out_turns: number;
  summary_facts_count: number;
  summary_cache_hit: boolean;
  retrieved_history_hits: number;
  long_term_memory_count: number;
  layer_tokens: ContextLayerTokens;
}

export interface TraceEdge { from: string; to: string; label: string | null }
export interface TraceStep {
  step_index: number;
  node: string;
  category: TraceCategory;
  duration_ms: number;
  summary: Record<string, JsonValue>;
  error?: string;
  decision?: string;
  route?: string;
  tools?: string[];
  ready_count?: number;
  blocked_tools?: string[];
  total?: number;
  success?: number;
  blocked?: number;
  failed?: number;
  evidence_count?: number;
  chars?: number;
  guard_flags?: number;
  status?: string;
  [key: string]: JsonValue | Record<string, JsonValue> | undefined;
}

export interface GuardFlag {
  type: string;
  ids?: string[];
  [key: string]: JsonValue | undefined;
}

export interface TraceNode {
  node: string;
  step_index?: number;
  category?: TraceCategory;
  duration_ms?: number;
  summary?: Record<string, JsonValue>;
  error?: string;
  decision?: string;
  route?: string;
  tools?: string[];
  ready_count?: number;
  blocked_tools?: string[];
  total?: number;
  success?: number;
  blocked?: number;
  failed?: number;
  evidence_count?: number;
  chars?: number;
  guard_flags?: number;
  [key: string]: JsonValue | undefined;
}

interface EvidenceBase { task_id?: string; tool_name?: ToolName }
export interface ToolResultEvidence extends EvidenceBase { kind: "tool_result"; content: JsonValue }
export interface RagChunkEvidence extends EvidenceBase {
  kind: "rag_chunk";
  chunk_id?: string | number | null;
  title?: string | null;
  content?: string | null;
  metadata: Record<string, JsonValue>;
}
export type Evidence = ToolResultEvidence | RagChunkEvidence;
export type EvidenceMap = Record<string, Evidence>;

export interface ApprovalTask {
  task_id: string;
  tool_name: ToolName;
  arguments: Record<string, JsonValue>;
  scope?: string;
  client_id?: string | null;
  reason?: string | null;
}

export interface PendingApprovalPayload {
  approval_id: number;
  approval_type: ApprovalType;
  summary: string;
  client_id: string | null;
  scope: string;
  tasks: ApprovalTask[];
  thread_id?: string | null;
  session_id?: number | null;
  execution_status?: ApprovalExecutionStatus;
  execution_error?: string | null;
  retry_count?: number;
}

export interface ApprovalItem {
  id: number;
  requester_id: number;
  requester_username: string | null;
  requester_role: UserRole | null;
  scope: string;
  client_id: string | null;
  reason: ApprovalType;
  status: ApprovalStatus;
  thread_id: string | null;
  session_id: number | null;
  approval_type: ApprovalType;
  tool_name: string;
  arguments_json: { tasks: ApprovalTask[]; evidence?: EvidenceMap };
  summary: string;
  approver_id: number | null;
  approver_username: string | null;
  decision_note: string | null;
  decided_at: string | null;
  version: number;
  execution_status: ApprovalExecutionStatus;
  execution_error: string | null;
  retry_count: number;
  result_message_id: number | null;
  created_at: string;
}

export interface ApprovalDecisionRequest {
  decision: "approved" | "rejected";
  decision_note?: string | null;
  edited_arguments?: Record<string, JsonValue> | null;
}

export interface ApprovalDecisionResponse {
  approval: ApprovalItem;
  accepted: boolean;
  idempotent_replay: boolean;
  execution_status: ApprovalExecutionStatus;
  session_id: number | null;
  message_id: number | null;
  answer: string;
  evidence: EvidenceMap;
  trace: TraceStep[];
  usage: Partial<Usage>;
  guard_flags: GuardFlag[];
  llm_calls: LLMCallRecord[];
  context_metrics: ContextMetrics;
  trace_edges: TraceEdge[];
}

export interface ApprovalStatusEvent {
  event: string;
  approval_id: number;
  status: ApprovalStatus;
  execution_status: ApprovalExecutionStatus;
  execution_error?: string | null;
  retry_count?: number;
  version?: number;
  session_id?: number | null;
  result_message_id?: number | null;
  answer_preview?: string;
  evidence_count?: number;
}

export interface RiskAlertTicketItem {
  id: number;
  ticket_no: string;
  client_id: string;
  alert_type: "margin_warning" | "suitability_mismatch" | "concentration_risk";
  severity: "low" | "medium" | "high" | "critical";
  title: string;
  detail: string;
  created_by_user_id: number;
  approval_request_id: number | null;
  status: "open";
  created_at: string;
}

export interface MessageMetadata {
  trace_id?: string | null;
  feedback?: MessageFeedbackMetadata | null;
  evidence?: EvidenceMap;
  trace?: TraceNode[];
  usage?: Partial<Usage>;
  guard_flags?: GuardFlag[];
  llm_calls?: LLMCallRecord[];
  context_metrics?: ContextMetrics;
  trace_edges?: TraceEdge[];
  status?: "completed" | "pending_approval" | "stopped_by_user";
  stopped_by_user?: boolean;
  approval_id?: number;
  approval?: PendingApprovalPayload & { status: ApprovalStatus };
  approval_decision?: "approved" | "rejected";
}

export interface ChatMessage { id: number; role: "user" | "assistant"; content: string; metadata_json: MessageMetadata; created_at: string }
export interface ChatRequest { session_id: number | null; message: string; retrieval_mode: RetrievalMode }
export interface ChatResponse {
  session_id: number;
  message_id: number;
  answer: string;
  evidence: EvidenceMap;
  trace: TraceStep[];
  usage: Usage;
  guard_flags: GuardFlag[];
  llm_calls: LLMCallRecord[];
  context_metrics: ContextMetrics;
  trace_edges: TraceEdge[];
  status: "completed" | "pending_approval";
  pending_approval: PendingApprovalPayload | null;
}

export interface AuditLogItem {
  id: number;
  actor_user_id: number | null;
  actor_username: string | null;
  actor_role: UserRole | null;
  action: string;
  resource: string;
  policy_decision: PolicyDecision | null;
  details: Record<string, JsonValue>;
  created_at: string;
}
export type AuditLog = AuditLogItem;

export interface SessionInfoEvent { type: "session_info"; session_id: number; run_id?: string }
export interface NodeStartEvent { type: "node_start"; node: string }
export interface NodeEndEvent extends Omit<TraceNode, "node"> { type: "node_end"; node: string; duration_ms: number }
export interface TokenEvent { type: "token"; delta: string }
export interface EvidenceEvent { type: "evidence"; evidence: EvidenceMap }
export interface ApprovalRequiredEvent extends PendingApprovalPayload {
  trace_id?: string | null;
  type: "approval_required";
  message_id: number;
  answer?: string;
  evidence?: EvidenceMap;
}
export interface DoneEvent {
  type: "done";
  run_id?: string;
  session_id: number;
  message_id: number | null;
  trace_id?: string | null;
  answer?: string;
  evidence?: EvidenceMap;
  trace?: TraceStep[];
  usage?: Partial<Usage>;
  guard_flags?: GuardFlag[];
  llm_calls?: LLMCallRecord[];
  context_metrics?: ContextMetrics;
  trace_edges?: TraceEdge[];
  status: "completed" | "pending_approval" | "stopped_by_user";
}
export interface ErrorEvent { type: "error"; run_id?: string; trace_id?: string | null; message: string }
export type ChatStreamEvent = SessionInfoEvent | NodeStartEvent | NodeEndEvent | TokenEvent | EvidenceEvent | ApprovalRequiredEvent | DoneEvent | ErrorEvent;

export type TraceSource = "chat" | "chat_stream" | "approval_resume" | "eval";
export type TraceStatus = "running" | "completed" | "pending_approval" | "stopped_by_user" | "error";
export type PromptLabel = "production" | "staging" | "draft" | "archived";
export type FeedbackRating = "thumbs_up" | "thumbs_down";
export type TraceScoreSource = "user" | "online_eval" | "admin";

export interface PromptTemplateOut {
  id: number;
  name: string;
  version: number;
  label: PromptLabel;
  description: string;
  content: string;
  sha256: string;
  model_config_json: Record<string, JsonValue>;
  created_by: string | null;
  created_at: string;
}

export interface PromptFamilyOut {
  name: string;
  production: PromptTemplateOut | null;
  versions: PromptTemplateOut[];
}

export interface PromptVersionCreate {
  content: string;
  label?: PromptLabel;
  description?: string;
  model_config?: Record<string, JsonValue>;
}

export interface PromptPromoteRequest { label: PromptLabel }

export interface TraceScoreOut {
  id: number;
  trace_id: string | null;
  observation_id: string | null;
  message_id: number | null;
  name: string;
  source: TraceScoreSource;
  value: number | null;
  string_value: string | null;
  comment: string;
  metadata_json: Record<string, JsonValue>;
  created_by_user_id: number | null;
  created_by_username: string | null;
  created_at: string;
}

export interface TraceScoreCreate {
  name: string;
  value?: number | null;
  string_value?: string | null;
  comment?: string;
  observation_id?: string | null;
}

export interface MessageFeedbackRequest { rating: FeedbackRating; comment?: string }

export interface MessageFeedbackMetadata {
  rating: FeedbackRating;
  comment: string;
  updated_at: string;
}

export interface AgentTraceOut {
  id: number;
  trace_id: string;
  source: TraceSource;
  status: TraceStatus;
  name: string;
  session_id: number | null;
  message_id: number | null;
  eval_run_id: number | null;
  eval_case_result_id: number | null;
  approval_request_id: number | null;
  thread_id: string | null;
  user_id: number | null;
  username: string | null;
  user_role: UserRole | null;
  input_preview: string;
  output_preview: string;
  total_latency_ms: number;
  llm_latency_ms: number;
  llm_call_count: number;
  fallback_count: number;
  guard_flag_count: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_hit_rate: number;
  models_used_json: string[];
  tags_json: string[];
  prompt_versions_json?: Record<string, number>;
  metadata_json: Record<string, JsonValue>;
  error_message: string | null;
  started_at: string;
  ended_at: string | null;
  created_at: string;
}

export interface AgentObservationOut {
  id: number;
  observation_id: string;
  trace_id: string;
  parent_observation_id: string | null;
  obs_type: "span" | "generation" | "event";
  name: string;
  stage: string | null;
  level: "DEFAULT" | "WARNING" | "ERROR";
  status: "ok" | "error" | "fallback" | "interrupted";
  sequence: number;
  start_offset_ms: number;
  duration_ms: number;
  model: string | null;
  requested_model: string | null;
  is_fallback: boolean;
  attempt_index: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  input_json: JsonValue;
  output_json: JsonValue;
  metadata_json: Record<string, JsonValue>;
  error_message: string | null;
  started_at: string;
  ended_at: string | null;
}

export interface AgentTraceDetailOut extends AgentTraceOut {
  observations: AgentObservationOut[];
  scores?: TraceScoreOut[];
}

export interface TraceListResponse { total: number; items: AgentTraceOut[] }

export interface TraceSummaryOut {
  total_traces: number;
  error_traces: number;
  error_rate: number;
  fallback_traces: number;
  fallback_rate: number;
  avg_latency_ms: number;
  p50_latency_ms: number;
  p95_latency_ms: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_cached_tokens: number;
  cache_hit_rate: number;
  feedback_up_count?: number;
  feedback_down_count?: number;
  online_red_checked_count?: number;
  online_red_fail_count?: number;
  by_source: Record<string, number>;
  by_status: Record<string, number>;
  by_model: Record<string, number>;
  daily_series: { date: string; count: number; error_count: number; avg_latency_ms: number; prompt_tokens: number }[];
}

export interface TraceCleanupResponse { deleted_traces: number; deleted_observations: number; retention_days: number }

export interface TraceFilters {
  source?: TraceSource;
  status?: TraceStatus;
  user_role?: UserRole;
  model?: string;
  has_fallback?: boolean;
  has_error?: boolean;
  has_guard_flags?: boolean;
  has_red_alert?: boolean;
  feedback?: FeedbackRating;
  prompt_version?: string;
  search?: string;
  min_latency_ms?: number;
  days?: number;
  limit?: number;
  offset?: number;
}
