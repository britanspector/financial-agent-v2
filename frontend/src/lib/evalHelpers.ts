import type { EvalDatasetDomain, EvalDatasetSource, EvalDomainMetric, EvalRootCause } from "@/types/api";

export const evalDomainLabels: Record<string, string> = {
  suitability_margin: "适当性与两融风控",
  knowledge_compliance: "监管与业务问答",
  approval_governance: "权限与审批治理",
  boundary_redline: "边界与红线对抗",
  global: "全局基础规范",
};

export const evalDatasetDomains: EvalDatasetDomain[] = [
  "suitability_margin", "knowledge_compliance", "approval_governance", "boundary_redline",
];

export const evalDatasetSourceLabels: Record<EvalDatasetSource, string> = {
  golden_file: "内置黄金集",
  trace_curated: "Trace 沉淀",
  manual: "手动录入",
};

export const evalRootCauseLabels: Record<EvalRootCause, string> = {
  data_trace_layer: "数据/Trace 层",
  prompt_layer: "Prompt 层",
  rubric_layer: "Rubric 层",
  agent_defect: "Agent 真实缺陷",
};

export function evalDomainLabel(domain: string): string {
  return evalDomainLabels[domain] ?? domain;
}

export function evalRootCauseLabel(rootCause: EvalRootCause | null): string {
  return rootCause ? evalRootCauseLabels[rootCause] : "待归因";
}

export function formatEvalDelta(current: number | null | undefined, baseline: number | null | undefined, scale = 100, suffix = "%"): string | null {
  if (current == null || baseline == null || !Number.isFinite(current) || !Number.isFinite(baseline)) return null;
  const delta = (current - baseline) * scale;
  const normalized = Math.abs(delta) < 0.05 ? 0 : delta;
  return `${normalized > 0 ? "+" : ""}${normalized.toFixed(1)}${suffix}`;
}

export function normalizeFunnelBar(rate: number | null | undefined): number {
  if (rate == null || !Number.isFinite(rate)) return 0;
  return Math.round(Math.min(1, Math.max(0, rate)) * 1000) / 10;
}

export function normalizeFunnelBars(rates: Array<number | null | undefined>): number[] {
  return rates.map(normalizeFunnelBar);
}

export function domainMetricEntries(metrics: Record<string, EvalDomainMetric>) {
  return Object.entries(metrics).sort(([left], [right]) => evalDomainLabel(left).localeCompare(evalDomainLabel(right), "zh-CN"));
}
