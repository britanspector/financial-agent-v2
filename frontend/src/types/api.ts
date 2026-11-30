export type UserRole = "advisor" | "compliance" | "admin";
export type RetrievalMode = "auto" | "hybrid" | "bm25";
export type PolicyDecision = "ALLOW" | "REQUIRE_APPROVAL" | "DENY";

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | { [key: string]: JsonValue };

export interface User {
  id: number;
  username: string;
  role: UserRole;
  allowed_client_ids: string[];
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  user: User;
}

export interface Session {
  id: number;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface Usage {
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  latency_ms: number;
}

export interface GuardFlag {
  type: string;
  ids?: string[];
  [key: string]: JsonValue | undefined;
}

export interface TraceNode {
  node: string;
  duration_ms?: number;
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

interface EvidenceBase {
  task_id?: string;
  tool_name?: string;
}

export interface ToolResultEvidence extends EvidenceBase {
  kind: "tool_result";
  content: JsonValue;
}

export interface RagChunkEvidence extends EvidenceBase {
  kind: "rag_chunk";
  chunk_id?: string | number | null;
  title?: string | null;
  content?: string | null;
  metadata: Record<string, JsonValue>;
}

export type Evidence = ToolResultEvidence | RagChunkEvidence;
export type EvidenceMap = Record<string, Evidence>;

export interface MessageMetadata {
  evidence?: EvidenceMap;
  trace?: TraceNode[];
  usage?: Partial<Usage>;
  guard_flags?: GuardFlag[];
}

export interface ChatMessage {
  id: number;
  role: "user" | "assistant" | string;
  content: string;
  metadata_json: MessageMetadata;
  created_at: string;
}

export interface ChatRequest {
  session_id: number | null;
  message: string;
  retrieval_mode: RetrievalMode;
}

export interface ChatResponse {
  session_id: number;
  message_id: number;
  answer: string;
  evidence: EvidenceMap;
  trace: TraceNode[];
  usage: Usage;
  guard_flags: GuardFlag[];
}

export interface AuditLog {
  id: number;
  actor_user_id: number | null;
  action: string;
  resource: string;
  policy_decision: PolicyDecision | null;
  details: Record<string, JsonValue>;
  created_at: string;
}

export interface SessionInfoEvent {
  type: "session_info";
  session_id: number;
}

export interface NodeStartEvent {
  type: "node_start";
  node: string;
}

export interface NodeEndEvent extends Omit<TraceNode, "node"> {
  type: "node_end";
  node: string;
  duration_ms: number;
}

export interface TokenEvent {
  type: "token";
  delta: string;
}

export interface EvidenceEvent {
  type: "evidence";
  evidence: EvidenceMap;
}

export interface DoneEvent {
  type: "done";
  session_id: number;
  message_id: number;
  answer: string;
  usage: Usage;
  guard_flags: GuardFlag[];
}

export interface ErrorEvent {
  type: "error";
  message: string;
}

export type ChatStreamEvent =
  | SessionInfoEvent
  | NodeStartEvent
  | NodeEndEvent
  | TokenEvent
  | EvidenceEvent
  | DoneEvent
  | ErrorEvent;
