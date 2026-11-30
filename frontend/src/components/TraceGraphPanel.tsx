import { useMemo, useState } from "react";
import { ChevronDown, ChevronRight, CircleStop, GitBranch, PauseCircle, Play } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { formatToolName } from "@/lib/formatters";
import { nodeLabels, resolvedTraceEdges, traceCategory, traceCategoryLabels } from "@/lib/telemetry";
import { cn } from "@/lib/utils";
import type { MessageMetadata, TraceEdge, TraceNode } from "@/types/api";

const categoryStyles = {
  context: "border-sky-200 bg-sky-50 text-sky-800",
  llm: "border-indigo-200 bg-indigo-50 text-indigo-800",
  control: "border-slate-300 bg-slate-50 text-slate-800",
  tool: "border-emerald-200 bg-emerald-50 text-emerald-800",
  hitl: "border-amber-300 bg-amber-50 text-amber-900",
} as const;

const edgeLabels: Record<string, string> = {
  execute: "执行", approval: "转人工审批", approved: "已批准", rejected: "已驳回",
  repair: "修复计划", replan: "证据重规划", write: "生成答案",
};

function edgeForStep(edges: TraceEdge[], step: TraceNode, index: number): TraceEdge | undefined {
  if (edges[index]?.to === step.node) return edges[index];
  const expectedFrom = index === 0 ? "START" : undefined;
  return edges.find((edge, edgeIndex) => edgeIndex >= Math.max(0, index - 1) && edge.to === step.node && (!expectedFrom || edge.from === expectedFrom))
    ?? edges.find((edge) => edge.to === step.node);
}

function Connector({ edge }: { edge?: TraceEdge }) {
  const label = edge?.label;
  const highlighted = label && ["replan", "repair", "approval"].includes(label);
  return <div className="relative flex h-12 items-center justify-center" aria-label={label ? `分支：${label}` : "下一节点"}>
    <svg className="h-12 w-7 overflow-visible" viewBox="0 0 28 48" aria-hidden="true"><defs><marker id="trace-arrow" markerWidth="7" markerHeight="7" refX="5" refY="3.5" orient="auto"><path d="M0,0 L7,3.5 L0,7 z" fill="#94a3b8" /></marker></defs><path d="M14 2 V41" stroke="#94a3b8" strokeWidth="1.5" strokeDasharray={highlighted ? "4 3" : undefined} markerEnd="url(#trace-arrow)" /></svg>
    {label && <span className={cn("absolute left-[calc(50%+17px)] whitespace-nowrap rounded-full border px-2 py-0.5 text-[11px] font-semibold", highlighted ? "border-amber-300 bg-amber-50 text-amber-800" : "border-slate-200 bg-white text-slate-600")}>{edgeLabels[label] ?? label}</span>}
  </div>;
}

function DetailGrid({ step }: { step: TraceNode }) {
  const details: Array<[string, string]> = [];
  if (step.tools?.length) details.push(["计划工具", step.tools.map(formatToolName).join("、")]);
  if (step.ready_count !== undefined) details.push(["就绪 / 阻断", `${step.ready_count} / ${step.blocked_tools?.length ?? 0}`]);
  if (step.blocked_tools?.length) details.push(["阻断工具", step.blocked_tools.map(formatToolName).join("、")]);
  if (step.decision) details.push(["门控决策", step.decision]);
  if (step.route) details.push(["后续路由", step.route]);
  if (step.total !== undefined) details.push(["工具执行", `总计 ${step.total} · 成功 ${step.success ?? 0} · 阻断 ${step.blocked ?? 0} · 失败 ${step.failed ?? 0}`]);
  if (step.evidence_count !== undefined) details.push(["证据数量", `${step.evidence_count} 条`]);
  if (step.guard_flags !== undefined) details.push(["护栏标记", `${step.guard_flags} 项`]);
  if (!details.length && step.summary) {
    Object.entries(step.summary).forEach(([key, value]) => details.push([key, Array.isArray(value) ? value.join("、") : String(value)]));
  }
  return details.length ? <dl className="mt-3 grid gap-2 border-t border-current/10 pt-3 text-xs">{details.map(([label, value]) => <div key={label} className="grid grid-cols-[76px_1fr] gap-2"><dt className="opacity-60">{label}</dt><dd className="break-words font-medium">{value}</dd></div>)}</dl> : <p className="mt-3 border-t border-current/10 pt-3 text-xs opacity-60">该节点未记录额外结构化明细</p>;
}

export function TraceGraphPanel({ metadata }: { metadata?: MessageMetadata }) {
  const trace = metadata?.trace ?? [];
  const interrupted = metadata?.status === "pending_approval";
  const edges = useMemo(() => resolvedTraceEdges(trace, metadata?.trace_edges, interrupted), [trace, metadata?.trace_edges, interrupted]);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  if (!trace.length) return <div className="rounded-xl border border-dashed border-slate-300 bg-white px-5 py-12 text-center text-sm text-slate-400"><GitBranch className="mx-auto mb-2 size-6" />暂无执行路径数据</div>;
  const endEdge = edges.find((edge) => edge.to === "END");
  return <div>
    <div className="mb-4 rounded-xl border border-slate-200 bg-white p-4"><div className="flex items-center justify-between gap-3"><div><h3 className="text-sm font-semibold text-slate-800">本次实际执行路径</h3><p className="mt-1 text-xs text-slate-500">{trace.length} 个已执行步骤 · 点击节点查看结构化明细</p></div><Badge variant={interrupted ? "warning" : "success"}>{interrupted ? "等待审批" : "执行完成"}</Badge></div></div>
    <div className="mx-auto max-w-[420px] px-2 pb-4">
      <div className="mx-auto flex w-fit items-center gap-2 rounded-full bg-slate-900 px-4 py-2 text-xs font-bold tracking-wide text-white"><Play className="size-3 fill-current" />START</div>
      {trace.map((step, index) => {
        const category = traceCategory(step);
        const isOpen = expanded.has(index);
        return <div key={`${step.node}-${step.step_index ?? index}`}>
          <Connector edge={edgeForStep(edges, step, index)} />
          <button type="button" aria-expanded={isOpen} onClick={() => setExpanded((current) => { const next = new Set(current); if (next.has(index)) next.delete(index); else next.add(index); return next; })} className={cn("w-full rounded-xl border p-4 text-left shadow-sm transition hover:-translate-y-0.5 hover:shadow-md", categoryStyles[category])}>
            <div className="flex items-start gap-3"><span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-white/80 font-mono text-xs font-bold">{step.step_index ?? index + 1}</span><div className="min-w-0 flex-1"><div className="flex items-center justify-between gap-2"><div><p className="text-sm font-semibold">{nodeLabels[step.node] ?? step.node}</p><p className="mt-0.5 font-mono text-[11px] opacity-60">{step.node}</p></div>{isOpen ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}</div><div className="mt-2 flex flex-wrap gap-1.5"><span className="rounded-full bg-white/75 px-2 py-0.5 text-[11px] font-medium">{traceCategoryLabels[category]}</span><span className="rounded-full bg-white/75 px-2 py-0.5 font-mono text-[11px]">{step.duration_ms ?? 0} ms</span></div>{isOpen && <DetailGrid step={step} />}</div></div>
          </button>
        </div>;
      })}
      <Connector edge={endEdge} />
      <div className={cn("mx-auto flex w-fit items-center gap-2 rounded-full px-4 py-2 text-xs font-bold", interrupted ? "border border-amber-300 bg-amber-50 text-amber-800" : "bg-slate-700 text-white")}>{interrupted ? <PauseCircle className="size-4" /> : <CircleStop className="size-4" />}{interrupted ? "已挂起等待审批" : "END"}</div>
    </div>
  </div>;
}
