import type { LLMCallRecord, MemoryCategory, TraceCategory, TraceEdge, TraceNode } from "@/types/api";

export interface LatencyBar {
  label: string;
  node: string;
  category: TraceCategory;
  duration_ms: number;
  sharePct: number;
}

const nodeCategories: Record<string, TraceCategory> = {
  load_context: "context",
  planner: "llm",
  validator: "control",
  prepare_approval: "tool",
  human_approval: "hitl",
  executor: "tool",
  evidence_gate: "llm",
  writer: "llm",
  post_guard: "control",
};

export const nodeLabels: Record<string, string> = {
  load_context: "上下文装载",
  planner: "任务规划",
  validator: "计划校验与权限门控",
  prepare_approval: "审批前核查",
  human_approval: "人工审批",
  executor: "工具执行与检索",
  evidence_gate: "证据充分性校验",
  writer: "答案生成",
  post_guard: "输出合规护栏",
};

export const memoryCategoryLabels: Record<MemoryCategory, string> = {
  preference: "偏好设置",
  watched_entity: "关注客户与标的",
  domain_constraint: "业务与合规约束",
  risk_note: "风险备注",
};

export const traceCategoryLabels: Record<TraceCategory, string> = {
  context: "上下文",
  llm: "模型调用",
  control: "流程控制",
  tool: "工具 / RAG",
  hitl: "人工审批",
};

export function traceCategory(node: TraceNode): TraceCategory {
  return node.category ?? nodeCategories[node.node] ?? "control";
}

export function aggregateLatency(trace: TraceNode[]) {
  const totalRunLatency = trace.reduce((sum, step) => sum + Math.max(0, step.duration_ms ?? 0), 0);
  const stages: LatencyBar[] = trace.map((step) => {
    const duration_ms = Math.max(0, step.duration_ms ?? 0);
    return {
      label: nodeLabels[step.node] ?? step.node,
      node: step.node,
      category: traceCategory(step),
      duration_ms,
      sharePct: totalRunLatency ? duration_ms / totalRunLatency * 100 : 0,
    };
  });
  const llmLatencySubtotal = stages.filter((stage) => stage.category === "llm").reduce((sum, stage) => sum + stage.duration_ms, 0);
  return {
    totalRunLatency,
    llmLatencySubtotal,
    nonLlmLatencySubtotal: totalRunLatency - llmLatencySubtotal,
    stages,
  };
}

export function aggregateLlmTokens(calls: LLMCallRecord[]) {
  const totals = calls.reduce((result, call) => ({
    totalPromptTokens: result.totalPromptTokens + call.prompt_tokens,
    totalCompletionTokens: result.totalCompletionTokens + call.completion_tokens,
    totalCachedTokens: result.totalCachedTokens + call.cached_tokens,
  }), { totalPromptTokens: 0, totalCompletionTokens: 0, totalCachedTokens: 0 });
  return {
    ...totals,
    overallCacheHitRate: totals.totalPromptTokens ? totals.totalCachedTokens / totals.totalPromptTokens : 0,
    llmCallCount: calls.length,
  };
}

export function synthesizeTraceEdges(trace: TraceNode[], interrupted = false): TraceEdge[] {
  if (!trace.length) return [];
  const edges: TraceEdge[] = [{ from: "START", to: trace[0].node, label: null }];
  for (let index = 1; index < trace.length; index += 1) {
    edges.push({ from: trace[index - 1].node, to: trace[index].node, label: null });
  }
  if (!interrupted) edges.push({ from: trace.at(-1)!.node, to: "END", label: null });
  return edges;
}

export function resolvedTraceEdges(trace: TraceNode[], edges: TraceEdge[] | undefined, interrupted = false): TraceEdge[] {
  return edges?.length ? edges : synthesizeTraceEdges(trace, interrupted);
}
