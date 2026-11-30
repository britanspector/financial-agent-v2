import { Clock3, Cpu, Database, Layers3, TimerReset, Zap } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { aggregateLatency, aggregateLlmTokens, traceCategoryLabels } from "@/lib/telemetry";
import { cn } from "@/lib/utils";
import type { ContextMetrics, MessageMetadata, TraceCategory } from "@/types/api";

const colors: Record<TraceCategory, string> = { context: "bg-sky-500", llm: "bg-indigo-500", control: "bg-slate-500", tool: "bg-emerald-500", hitl: "bg-amber-500" };
const layerMeta = [
  ["system_and_tools", "系统与工具前缀", "bg-slate-600"],
  ["long_term_memory", "长期记忆", "bg-teal-500"],
  ["stable_summary", "稳定摘要", "bg-indigo-500"],
  ["retrieved_history", "历史召回", "bg-amber-500"],
  ["recent_turns", "最近对话原文", "bg-sky-500"],
] as const;

const n = (value: number | undefined) => (value ?? 0).toLocaleString("zh-CN");
const pct = (value: number) => `${value.toFixed(1)}%`;
function duration(value: number) { return value >= 1000 ? `${(value / 1000).toFixed(2)} s` : `${value} ms`; }

function Metric({ label, value, detail, icon: Icon }: { label: string; value: string; detail?: string; icon: typeof Clock3 }) {
  return <div className="rounded-xl border border-slate-200 bg-white p-3"><div className="flex items-center gap-1.5 text-xs text-slate-500"><Icon className="size-3.5" />{label}</div><p className="mt-1 font-mono text-base font-semibold text-slate-800">{value}</p>{detail && <p className="mt-0.5 text-[11px] text-slate-400">{detail}</p>}</div>;
}

function ContextBudget({ metrics }: { metrics?: ContextMetrics }) {
  if (!metrics?.layer_tokens) return <div className="rounded-xl border border-dashed border-slate-300 p-5 text-center text-sm text-slate-400">历史消息暂无 Context 分层指标</div>;
  const layers = layerMeta.map(([key, label, color]) => ({ key, label, color, tokens: metrics.layer_tokens[key] ?? 0 }));
  const layerTotal = layers.reduce((sum, layer) => sum + layer.tokens, 0);
  return <div className="rounded-xl border border-slate-200 bg-white p-4">
    <div className="mb-3 flex flex-wrap items-center justify-between gap-2"><h4 className="flex items-center gap-2 text-sm font-semibold text-slate-800"><Layers3 className="size-4 text-teal-600" />Context 5 层预算</h4><Badge>{metrics.strategy}</Badge></div>
    <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-3"><div><p className="text-slate-400">历史预算占用</p><p className="mt-0.5 font-mono font-semibold">{n(metrics.selected_history_tokens)} / {n(metrics.budget_tokens)} tokens</p></div><div><p className="text-slate-400">压缩比</p><p className="mt-0.5 font-mono font-semibold">{pct(metrics.compression_ratio * 100)}</p></div><div><p className="text-slate-400">摘要缓存</p><p className={cn("mt-0.5 font-semibold", metrics.summary_cache_hit ? "text-emerald-700" : "text-slate-600")}>{metrics.summary_cache_hit ? "命中" : "未命中"}</p></div><div><p className="text-slate-400">历史召回</p><p className="mt-0.5 font-semibold">{metrics.retrieved_history_hits} 条</p></div><div><p className="text-slate-400">注入长期记忆</p><p className="mt-0.5 font-semibold">{metrics.long_term_memory_count} 条</p></div></div>
    <div className="mt-4 flex h-3 overflow-hidden rounded-full bg-slate-100">{layers.map((layer) => <div key={layer.key} className={layer.color} style={{ width: `${layerTotal ? layer.tokens / layerTotal * 100 : 0}%` }} title={`${layer.label}: ${n(layer.tokens)} tokens`} />)}</div>
    <div className="mt-3 grid gap-2 sm:grid-cols-2">{layers.map((layer) => <div key={layer.key} className="flex items-center justify-between gap-2 text-xs"><span className="flex items-center gap-1.5 text-slate-600"><i className={cn("size-2 rounded-full", layer.color)} />{layer.label}</span><span className="font-mono font-medium text-slate-800">{n(layer.tokens)} tokens</span></div>)}</div>
  </div>;
}

export function BudgetLatencyPanel({ metadata }: { metadata?: MessageMetadata }) {
  const latency = aggregateLatency(metadata?.trace ?? []);
  const llmCalls = metadata?.llm_calls ?? [];
  const tokens = aggregateLlmTokens(llmCalls);
  const usage = metadata?.usage;
  const llmShare = latency.totalRunLatency ? latency.llmLatencySubtotal / latency.totalRunLatency * 100 : 0;
  const nonLlmShare = latency.totalRunLatency ? latency.nonLlmLatencySubtotal / latency.totalRunLatency * 100 : 0;
  const tokenKpis = llmCalls.length ? tokens : { totalPromptTokens: usage?.prompt_tokens ?? 0, totalCompletionTokens: usage?.completion_tokens ?? 0, totalCachedTokens: usage?.cached_tokens ?? 0, overallCacheHitRate: usage?.prompt_tokens ? (usage.cached_tokens ?? 0) / usage.prompt_tokens : 0, llmCallCount: 0 };
  return <div className="space-y-5">
    <section><div className="mb-3"><p className="text-[11px] font-semibold uppercase tracking-widest text-teal-700">Part 1</p><h3 className="text-base font-semibold text-slate-900">全环节耗时分析</h3><p className="mt-1 text-xs text-slate-500">按实际 trace 节点统计，展示端到端阶段耗时与占比。</p></div>
      <div className="grid grid-cols-3 gap-2"><Metric icon={Clock3} label="总耗时" value={duration(latency.totalRunLatency)} detail={`${n(latency.totalRunLatency)} ms`} /><Metric icon={Cpu} label="模型调用" value={`${n(latency.llmLatencySubtotal)} ms`} detail={`${pct(llmShare)} 占比`} /><Metric icon={TimerReset} label="数据/检索/控制" value={`${n(latency.nonLlmLatencySubtotal)} ms`} detail={`${pct(nonLlmShare)} 占比`} /></div>
      <div className="mt-3 space-y-3 rounded-xl border border-slate-200 bg-white p-4">{latency.stages.length ? latency.stages.map((stage, index) => <div key={`${stage.node}-${index}`}><div className="mb-1 flex items-center justify-between gap-2 text-xs"><span className="min-w-0 truncate font-medium text-slate-700">{index + 1}. {stage.label} <span className="text-slate-400">· {traceCategoryLabels[stage.category]}</span></span><span className="shrink-0 font-mono text-slate-600">{n(stage.duration_ms)} ms · {pct(stage.sharePct)}</span></div><div className="h-2 overflow-hidden rounded-full bg-slate-100"><div className={cn("h-full min-w-[2px] rounded-full", colors[stage.category])} style={{ width: `${stage.sharePct}%` }} /></div></div>) : <p className="py-4 text-center text-sm text-slate-400">暂无逐阶段耗时数据</p>}</div>
    </section>
    <div className="border-t border-slate-200" />
    <section><div className="mb-3"><p className="text-[11px] font-semibold uppercase tracking-widest text-indigo-700">Part 2</p><h3 className="text-base font-semibold text-slate-900">模型调用 Token 消耗、Prefix Cache 与 Context 预算分层</h3></div>
      <div className="grid grid-cols-2 gap-2"><Metric icon={Database} label="总输入 · Prompt" value={`${n(tokenKpis.totalPromptTokens)} tokens`} /><Metric icon={Zap} label="总输出 · Completion" value={`${n(tokenKpis.totalCompletionTokens)} tokens`} /><Metric icon={Database} label="缓存命中 · Cached" value={`${n(tokenKpis.totalCachedTokens)} tokens`} /><Metric icon={Zap} label="Prefix Cache 命中率" value={pct(tokenKpis.overallCacheHitRate * 100)} detail={llmCalls.length ? `${tokens.llmCallCount} 次模型调用` : "汇总口径"} /></div>
      <div className="mt-3 overflow-hidden rounded-xl border border-slate-200 bg-white"><div className="border-b border-slate-200 px-4 py-3"><h4 className="text-sm font-semibold text-slate-800">逐次模型调用明细</h4><p className="mt-0.5 text-xs text-slate-400">按执行顺序与精确 stage 归因</p></div>{llmCalls.length ? <div className="divide-y divide-slate-100">{[...llmCalls].sort((a, b) => a.call_index - b.call_index).map((call) => <article key={`${call.call_index}-${call.stage}`} className="p-4"><div className="flex items-start justify-between gap-2"><div className="min-w-0"><p className="text-sm font-semibold text-slate-800">#{call.call_index} {call.stage_label}</p><p className="mt-0.5 font-mono text-[11px] text-slate-400">stage: {call.stage}</p></div><Badge className="max-w-[150px] truncate" title={call.model}>{call.model || "unknown model"}</Badge></div><div className="mt-3 grid grid-cols-2 gap-x-3 gap-y-2 text-xs"><span>耗时 <b className="font-mono">{n(call.latency_ms)} ms</b></span><span>Prompt <b className="font-mono">{n(call.prompt_tokens)} tokens</b></span><span>Completion <b className="font-mono">{n(call.completion_tokens)} tokens</b></span><span>Cached <b className="font-mono">{n(call.cached_tokens)} tokens</b></span></div><div className="mt-3"><div className="mb-1 flex justify-between text-[11px] text-slate-500"><span>Cache 命中率</span><span className="font-mono">{pct(call.cache_hit_rate * 100)}</span></div><div className="h-1.5 rounded-full bg-slate-100"><div className="h-full rounded-full bg-teal-500" style={{ width: `${Math.min(100, call.cache_hit_rate * 100)}%` }} /></div></div></article>)}</div> : <div className="p-5 text-sm text-slate-500"><p>历史消息仅含汇总数据，新对话将展示逐次调用明细。</p><p className="mt-2 font-mono text-xs">Prompt {n(usage?.prompt_tokens)} tokens · Completion {n(usage?.completion_tokens)} tokens · Cached {n(usage?.cached_tokens)} tokens</p></div>}</div>
      <div className="mt-3"><ContextBudget metrics={metadata?.context_metrics} /></div>
    </section>
  </div>;
}
