import { useAuthStore } from "@/stores/useAuthStore";
import type { ApprovalDecisionRequest, ApprovalDecisionResponse, ApprovalItem, ApprovalStatus, EvalAttributionUpdatePayload, EvalAttributionUpdateResponse, EvalRunCreatePayload, EvalRunDetailOut, EvalRunOut, GoldenDatasetOut, MemoryCategory, MemoryCreatePayload, MemoryUpdatePayload, RiskAlertTicketItem, RubricOut, UserMemoryItem } from "@/types/api";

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

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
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
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export function listApprovals(status?: ApprovalStatus): Promise<ApprovalItem[]> {
  return apiFetch<ApprovalItem[]>(`/api/approvals${status ? `?status=${encodeURIComponent(status)}` : ""}`);
}
export function getApproval(id: number): Promise<ApprovalItem> { return apiFetch<ApprovalItem>(`/api/approvals/${id}`); }
export function decideApproval(id: number, payload: ApprovalDecisionRequest): Promise<ApprovalDecisionResponse> {
  return apiFetch<ApprovalDecisionResponse>(`/api/approvals/${id}/decide`, { method: "POST", body: JSON.stringify(payload) });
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
export function getEvalDataset(): Promise<GoldenDatasetOut> { return apiFetch<GoldenDatasetOut>("/api/evals/dataset"); }
export function listEvalRuns(): Promise<EvalRunOut[]> { return apiFetch<EvalRunOut[]>("/api/evals/runs"); }
export function getEvalRun(runId: number): Promise<EvalRunDetailOut> { return apiFetch<EvalRunDetailOut>(`/api/evals/runs/${runId}`); }
export function createEvalRun(payload: EvalRunCreatePayload): Promise<EvalRunDetailOut> {
  return apiFetch<EvalRunDetailOut>("/api/evals/runs", { method: "POST", body: JSON.stringify(payload) });
}
export function updateEvalCaseAttribution(caseResultId: number, payload: EvalAttributionUpdatePayload): Promise<EvalAttributionUpdateResponse> {
  return apiFetch<EvalAttributionUpdateResponse>(`/api/evals/cases/${caseResultId}/attribution`, { method: "PATCH", body: JSON.stringify(payload) });
}
