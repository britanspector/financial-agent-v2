import { useAuthStore } from "@/stores/useAuthStore";
import type { PolicyConfigItem, PolicyConfigList, PolicyValue, WorkbenchBootstrapResponse } from "@/types/api";
import type { AgentTraceDetailOut, TraceCleanupResponse, TraceFilters, TraceListResponse, TraceSummaryOut } from "@/types/api";
import type { ApprovalDecisionRequest, ApprovalDecisionResponse, ApprovalItem, ApprovalStatus, ApprovalStatusEvent, EvalAttributionUpdatePayload, EvalAttributionUpdateResponse, EvalProgressEvent, EvalRerunFailedPayload, EvalRunCreatePayload, EvalRunDetailOut, EvalRunOut, MemoryCategory, MemoryCreatePayload, MemoryUpdatePayload, RiskAlertTicketItem, RubricOut, UserMemoryItem } from "@/types/api";
import type {
  EvalDatasetDraftOut, EvalDatasetFilters, EvalDatasetItemCreate, EvalDatasetItemOut, EvalDatasetItemUpdate,
  EvalDatasetOut, EvalDatasetSyncOut, PlaygroundModelsOut, PlaygroundRunOut, PlaygroundRunRequest,
} from "@/types/api";
import type {
  MessageFeedbackRequest, PromptFamilyOut, PromptPromoteRequest, PromptTemplateOut,
  PromptVersionCreate, TraceScoreCreate, TraceScoreOut,
} from "@/types/api";

export class ApiError extends Error {
  readonly status: number;
  readonly detail?: unknown;

  constructor(message: string, status: number, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function fetchResponse(path: string, init: RequestInit): Promise<Response> {
  const token = useAuthStore.getState().token;
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");

  const response = await fetch(path, { ...init, headers });
  if (response.status === 401) useAuthStore.getState().logout();
  if (!response.ok) {
    let detail: unknown;
    try { detail = (await response.json()).detail; } catch { detail = response.statusText; }
    throw new ApiError(typeof detail === "string" ? detail : `请求失败 (${response.status})`, response.status, detail);
  }
  return response;
}

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetchResponse(path, init);
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

function generateIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export function getWorkbenchBootstrap(): Promise<WorkbenchBootstrapResponse> {
  return apiFetch<WorkbenchBootstrapResponse>("/api/workbench/bootstrap");
}

export function getTraceSummary(days = 7, signal?: AbortSignal): Promise<TraceSummaryOut> {
  return apiFetch(`/api/traces/summary?days=${days}`, { signal });
}

export function listTraces(filters: TraceFilters = {}, signal?: AbortSignal): Promise<TraceListResponse> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== "") params.set(key, String(value));
  }
  return apiFetch(`/api/traces?${params}`, { signal });
}

export function getTraceDetail(traceId: string, signal?: AbortSignal): Promise<AgentTraceDetailOut> {
  return apiFetch(`/api/traces/${encodeURIComponent(traceId)}`, { signal });
}

export function createTraceScore(traceId: string, payload: TraceScoreCreate): Promise<TraceScoreOut> {
  return apiFetch(`/api/traces/${encodeURIComponent(traceId)}/scores`, { method: "POST", body: JSON.stringify(payload) });
}

export function runOnlineRedCheck(traceId: string): Promise<TraceScoreOut> {
  return apiFetch(`/api/traces/${encodeURIComponent(traceId)}/online-red-check`, { method: "POST" });
}

export function listPrompts(signal?: AbortSignal): Promise<PromptFamilyOut[]> {
  return apiFetch("/api/prompts", { signal });
}

export function listPromptVersions(name: string, signal?: AbortSignal): Promise<PromptTemplateOut[]> {
  return apiFetch(`/api/prompts/${encodeURIComponent(name)}/versions`, { signal });
}

export function createPromptVersion(name: string, payload: PromptVersionCreate): Promise<PromptTemplateOut> {
  return apiFetch(`/api/prompts/${encodeURIComponent(name)}/versions`, { method: "POST", body: JSON.stringify(payload) });
}

export function promotePromptVersion(name: string, version: number, payload: PromptPromoteRequest): Promise<PromptTemplateOut> {
  return apiFetch(`/api/prompts/${encodeURIComponent(name)}/versions/${version}/promote`, {
    method: "POST", body: JSON.stringify(payload),
  });
}

export function submitMessageFeedback(messageId: number, payload: MessageFeedbackRequest): Promise<TraceScoreOut> {
  return apiFetch(`/api/chat/messages/${messageId}/feedback`, { method: "POST", body: JSON.stringify(payload) });
}

export function cleanupTraces(days?: number): Promise<TraceCleanupResponse> {
  const query = days === undefined ? "" : `?days=${days}`;
  return apiFetch(`/api/traces/cleanup${query}`, { method: "POST" });
}

export function listPolicies(): Promise<PolicyConfigList> {
  return apiFetch<PolicyConfigList>("/api/policies");
}

export function updatePolicy(key: string, value: PolicyValue): Promise<PolicyConfigItem> {
  return apiFetch<PolicyConfigItem>(`/api/policies/${encodeURIComponent(key)}`, {
    method: "PUT",
    body: JSON.stringify({ value }),
  });
}

export function listApprovals(status?: ApprovalStatus): Promise<ApprovalItem[]> {
  return apiFetch<ApprovalItem[]>(`/api/approvals${status ? `?status=${encodeURIComponent(status)}` : ""}`);
}
export function getApproval(id: number): Promise<ApprovalItem> { return apiFetch<ApprovalItem>(`/api/approvals/${id}`); }
export function decideApproval(
  id: number,
  payload: ApprovalDecisionRequest,
  idempotencyKey = generateIdempotencyKey(),
): Promise<ApprovalDecisionResponse> {
  return apiFetch<ApprovalDecisionResponse>(`/api/approvals/${id}/decide`, {
    method: "POST",
    headers: { "Idempotency-Key": idempotencyKey },
    body: JSON.stringify(payload),
  });
}
export function retryApproval(id: number): Promise<ApprovalDecisionResponse> {
  return apiFetch<ApprovalDecisionResponse>(`/api/approvals/${id}/retry`, { method: "POST" });
}
export async function subscribeApprovalEvents(
  id: number,
  onEvent: (event: ApprovalStatusEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const token = useAuthStore.getState().token;
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(`/api/approvals/${id}/events`, { headers, signal });
  if (!response.ok || !response.body) return;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let currentEvent = "message";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.replace(/\r\n/g, "\n").split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        if (line.startsWith("event:")) {
          currentEvent = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          const raw = line.slice(5).trim();
          if (!raw) continue;
          try {
            const parsed = JSON.parse(raw) as ApprovalStatusEvent;
            if (currentEvent === "status" && parsed.approval_id) {
              onEvent(parsed);
            }
          } catch {
            // Ignore malformed keepalive frames.
          }
        } else if (line === "") {
          currentEvent = "message";
        }
      }
    }
  } catch {
    // Expected when AbortController cancels on unmount.
  } finally {
    reader.releaseLock();
  }
}
export function listRiskTickets(): Promise<RiskAlertTicketItem[]> { return apiFetch<RiskAlertTicketItem[]>("/api/risk-tickets"); }
export function listMemories(category?: MemoryCategory): Promise<UserMemoryItem[]> {
  return apiFetch<UserMemoryItem[]>(`/api/memories${category ? `?category=${encodeURIComponent(category)}` : ""}`);
}
export function createMemory(payload: MemoryCreatePayload): Promise<UserMemoryItem> {
  return apiFetch<UserMemoryItem>("/api/memories", { method: "POST", body: JSON.stringify(payload) });
}
export function updateMemory(id: number, payload: MemoryUpdatePayload): Promise<UserMemoryItem> {
  return apiFetch<UserMemoryItem>(`/api/memories/${id}`, { method: "PATCH", body: JSON.stringify(payload) });
}
export function deleteMemory(id: number): Promise<{ deleted: boolean }> {
  return apiFetch<{ deleted: boolean }>(`/api/memories/${id}`, { method: "DELETE" });
}

export function listEvalRubrics(): Promise<RubricOut[]> { return apiFetch<RubricOut[]>("/api/evals/rubrics"); }
export function getEvalDataset(filters: EvalDatasetFilters = {}, signal?: AbortSignal): Promise<EvalDatasetOut> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value) params.set(key, String(value));
  }
  return apiFetch(`/api/evals/dataset${params.size ? `?${params}` : ""}`, { signal });
}

export function getDatasetDraftFromTrace(traceId: string, signal?: AbortSignal): Promise<EvalDatasetDraftOut> {
  return apiFetch(`/api/evals/dataset/draft-from-trace/${encodeURIComponent(traceId)}`, { signal });
}

export function createEvalDatasetItem(payload: EvalDatasetItemCreate): Promise<EvalDatasetItemOut> {
  return apiFetch("/api/evals/dataset/items", { method: "POST", body: JSON.stringify(payload) });
}

export function updateEvalDatasetItem(caseId: string, payload: EvalDatasetItemUpdate): Promise<EvalDatasetItemOut> {
  return apiFetch(`/api/evals/dataset/items/${encodeURIComponent(caseId)}`, { method: "PATCH", body: JSON.stringify(payload) });
}

export function deleteEvalDatasetItem(caseId: string): Promise<void> {
  return apiFetch(`/api/evals/dataset/items/${encodeURIComponent(caseId)}`, { method: "DELETE" });
}

export function syncGoldenDataset(): Promise<EvalDatasetSyncOut> {
  return apiFetch("/api/evals/dataset/sync-golden", { method: "POST" });
}

export async function exportEvalDatasetJsonl(includeInactive = false): Promise<Blob> {
  const response = await fetchResponse(`/api/evals/dataset/export${includeInactive ? "?include_inactive=true" : ""}`, {});
  return response.blob();
}

export function getPlaygroundModels(signal?: AbortSignal): Promise<PlaygroundModelsOut> {
  return apiFetch("/api/traces/playground/models", { signal });
}

export function runPlayground(payload: PlaygroundRunRequest, signal?: AbortSignal): Promise<PlaygroundRunOut> {
  return apiFetch("/api/traces/playground/run", { method: "POST", body: JSON.stringify(payload), signal });
}
export function listEvalRuns(): Promise<EvalRunOut[]> { return apiFetch<EvalRunOut[]>("/api/evals/runs"); }
export function getEvalRun(runId: number): Promise<EvalRunDetailOut> { return apiFetch<EvalRunDetailOut>(`/api/evals/runs/${runId}`); }
export function createEvalRun(payload: EvalRunCreatePayload): Promise<EvalRunDetailOut> {
  return apiFetch<EvalRunDetailOut>("/api/evals/runs", { method: "POST", body: JSON.stringify(payload) });
}
export function cancelEvalRun(runId: number): Promise<EvalRunOut> {
  return apiFetch<EvalRunOut>(`/api/evals/runs/${runId}/cancel`, { method: "POST" });
}
export function rerunFailedEvalCases(runId: number, payload: EvalRerunFailedPayload = {}): Promise<EvalRunDetailOut> {
  return apiFetch<EvalRunDetailOut>(`/api/evals/runs/${runId}/rerun-failed`, { method: "POST", body: JSON.stringify(payload) });
}
export async function subscribeEvalEvents(
  runId: number,
  onEvent: (event: EvalProgressEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const token = useAuthStore.getState().token;
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(`/api/evals/runs/${runId}/events`, { headers, signal });
  if (!response.ok || !response.body) return;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let currentEvent = "message";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.replace(/\r\n/g, "\n").split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        if (line.startsWith("event:")) {
          currentEvent = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          const raw = line.slice(5).trim();
          if (!raw) continue;
          try {
            const parsed = JSON.parse(raw) as EvalProgressEvent;
            if (currentEvent === "progress" && parsed.run_id) {
              onEvent(parsed);
            }
          } catch {
            // Ignore malformed keepalive frames.
          }
        } else if (line === "") {
          currentEvent = "message";
        }
      }
    }
  } catch {
    // Expected when aborted on unmount or run switch.
  } finally {
    reader.releaseLock();
  }
}
export function updateEvalCaseAttribution(caseResultId: number, payload: EvalAttributionUpdatePayload): Promise<EvalAttributionUpdateResponse> {
  return apiFetch<EvalAttributionUpdateResponse>(`/api/evals/cases/${caseResultId}/attribution`, { method: "PATCH", body: JSON.stringify(payload) });
}
