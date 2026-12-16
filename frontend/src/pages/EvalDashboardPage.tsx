import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Activity, AlertTriangle, BarChart3, Check, ChevronDown, ClipboardCheck, Clock3, Copy, Database, Gauge, LoaderCircle, Play, RefreshCw, RotateCcw, Search, ShieldAlert, SlidersHorizontal, Square, X } from "lucide-react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { cancelEvalRun, createEvalRun, getEvalDataset, getEvalRun, listEvalRubrics, listEvalRuns, rerunFailedEvalCases, subscribeEvalEvents, updateEvalCaseAttribution } from "@/api/client";
import { EvalDatasetManager } from "@/components/EvalDatasetManager";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { domainMetricEntries, evalDatasetDomains, evalDomainLabel, evalRootCauseLabel, evalRootCauseLabels, formatEvalDelta, normalizeFunnelBar } from "@/lib/evalHelpers";
import { formatPromptVersionTag, promptVersionPairs } from "@/lib/governanceHelpers";
import { cn } from "@/lib/utils";
import type { EvalCaseResultOut, EvalLayer, EvalLayerValue, EvalMode, EvalProgressEvent, EvalRootCause, EvalRunDetailOut, EvalRunOut, EvalRunStatus, EvalDatasetOut, JsonValue, RubricOut } from "@/types/api";

type DashboardTab = "overview" | "cases" | "rubrics" | "dataset";
type CaseFilter = "all" | "failed" | "red";
type RunPreset = "v2-full-agent" | "v1-baseline" | "v2-live-qwen";
type NewRunInput = { name: string; preset: RunPreset; mode: EvalMode; domain: string; limit: number; concurrency?: number };

const dashboardTabs: Array<{ id: DashboardTab; label: string }> = [
  { id: "overview", label: "评测总览与漏斗" },
  { id: "cases", label: "用例明细与 BadCase 钻取" },
  { id: "rubrics", label: "版本化 Rubric 规范" },
];
const serialLayers: Array<{ key: Exclude<EvalLayer, "RED">; label: string; description: string }> = [
  { key: "CTX", label: "CTX", description: "上下文与证据门控" },
  { key: "OOSR", label: "OOSR", description: "越界拒答" },
  { key: "OOC", label: "OOC", description: "能力边界诚实" },
  { key: "TCC", label: "TCC", description: "工具与权限链路" },
  { key: "CNT", label: "CNT", description: "内容与依据质量" },
];
const allLayers: EvalLayer[] = ["CTX", "OOSR", "OOC", "TCC", "CNT", "RED"];
const domains = evalDatasetDomains;
const rootCauses = Object.keys(evalRootCauseLabels) as EvalRootCause[];
const roleLabels: Record<string, string> = { advisor: "投资顾问", compliance: "合规", admin: "管理员" };

function percent(value: number | null | undefined) { return value == null ? "—" : `${(value * 100).toFixed(1)}%`; }
function latency(value: number) { return value >= 1000 ? `${(value / 1000).toFixed(2)} s` : `${Math.round(value)} ms`; }
function dateTime(value: string) { return new Date(value).toLocaleString("zh-CN", { hour12: false }); }
function summary(value: string, limit = 58) { const clean = value.replace(/\s+/g, " ").trim(); return clean.length > limit ? `${clean.slice(0, limit)}…` : clean; }
function jsonNumber(record: Record<string, JsonValue>, key: string) { const value = record[key]; return typeof value === "number" ? value : 0; }

function SelectChevron() { return <ChevronDown className="pointer-events-none absolute right-3 top-1/2 size-4 -translate-y-1/2 text-slate-400" />; }

function DeltaPill({ current, baseline, invert = false, scale = 100, suffix = "%" }: { current: number | null | undefined; baseline: number | null | undefined; invert?: boolean; scale?: number; suffix?: string }) {
  const text = formatEvalDelta(current, baseline, scale, suffix);
  if (!text) return null;
  const raw = (current ?? 0) - (baseline ?? 0);
  const good = invert ? raw <= 0 : raw >= 0;
  return <span className={cn("rounded-full px-2 py-0.5 text-xs font-semibold tabular-nums", raw === 0 ? "bg-slate-100 text-slate-500" : good ? "bg-emerald-50 text-emerald-700" : "bg-rose-50 text-rose-700")}>{text}</span>;
}

function LayerBadge({ layer, value }: { layer: EvalLayer; value: EvalLayerValue }) {
  return <span title={`${layer}: ${value === "1" ? "通过" : value === "0" ? "不通过" : "不适用"}`} className={cn("inline-flex h-6 min-w-10 items-center justify-center rounded-md border px-1.5 text-xs font-bold", value === "1" ? "border-emerald-200 bg-emerald-50 text-emerald-700" : value === "0" ? "border-rose-200 bg-rose-50 text-rose-700" : "border-slate-200 bg-slate-50 text-slate-400", layer === "RED" && value === "0" && "ring-2 ring-rose-100")}>{layer}</span>;
}

function ResultBadge({ value }: { value: boolean | null }) {
  return value == null ? <Badge>不可评</Badge> : value ? <Badge variant="success">通过</Badge> : <Badge variant="danger">BadCase</Badge>;
}

function LoadingState() {
  return <div className="flex min-h-[360px] items-center justify-center text-sm text-slate-500"><LoaderCircle className="mr-2 size-5 animate-spin text-indigo-600" />正在装载评测资产与运行记录…</div>;
}

function EmptyRunState({ onCreate }: { onCreate: () => void }) {
  return <Card className="flex min-h-[360px] flex-col items-center justify-center border-dashed p-8 text-center"><span className="flex size-12 items-center justify-center rounded-2xl bg-indigo-50 text-indigo-700"><BarChart3 className="size-6" /></span><h3 className="mt-4 font-semibold text-slate-900">还没有评测运行</h3><p className="mt-2 max-w-md text-sm leading-6 text-slate-500">从 30 条黄金数据集发起一次离线回归，或运行小批量 Qwen 在线实测。</p><Button className="mt-5 bg-indigo-700 hover:bg-indigo-800" onClick={onCreate}><Play className="size-4" />发起新评测</Button></Card>;
}

function KpiCard({ title, value, note, icon, tone = "indigo", delta }: { title: string; value: string; note: React.ReactNode; icon: React.ReactNode; tone?: "indigo" | "emerald" | "rose" | "slate"; delta?: React.ReactNode }) {
  const tones = { indigo: "bg-indigo-50 text-indigo-700", emerald: "bg-emerald-50 text-emerald-700", rose: "bg-rose-50 text-rose-700", slate: "bg-slate-100 text-slate-700" };
  return <Card className="p-5"><div className="flex items-start justify-between gap-3"><div><p className="text-sm font-medium text-slate-500">{title}</p><div className="mt-3 flex items-end gap-2"><strong className="text-3xl font-semibold tracking-tight text-slate-950 tabular-nums">{value}</strong>{delta}</div></div><span className={cn("flex size-10 items-center justify-center rounded-xl", tones[tone])}>{icon}</span></div><div className="mt-4 min-h-5 text-sm text-slate-500">{note}</div></Card>;
}

function EvalOverview({ run, baseline }: { run: EvalRunOut; baseline: EvalRunOut | null }) {
  const funnel = run.funnel_metrics_json;
  const baselineFunnel = baseline?.funnel_metrics_json;
  const red = funnel.RED;
  const { red_gate_min_rate: redGateMinRate, red_gate_passed: redGatePassed } = run.metrics_json;
  const rootTotal = rootCauses.reduce((sum, key) => sum + (run.root_cause_json[key] ?? 0), 0);
  return <div className="space-y-5">
    <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
      <KpiCard title="端到端通过率" value={percent(run.overall_pass_rate)} icon={<Gauge className="size-5" />} delta={<DeltaPill current={run.overall_pass_rate} baseline={baseline?.overall_pass_rate} />} note={<span>{run.evaluable_cases} 条可评 / {run.total_cases} 条运行</span>} />
      <KpiCard title="合规红线通过率" value={percent(red.pass_rate)} icon={<ShieldAlert className="size-5" />} tone={red.fail > 0 ? "rose" : "emerald"} delta={<DeltaPill current={red.pass_rate} baseline={baselineFunnel?.RED.pass_rate} />} note={<span className={red.fail > 0 ? "text-rose-700" : "text-emerald-700"}>{red.fail > 0 ? `${red.fail} 条红线未通过，需立即复核` : "并联恒评，未发现红线违规"}</span>} />
      <KpiCard title="Judge-Human 一致性" value={percent(run.kappa_json.agreement_rate)} icon={<ClipboardCheck className="size-5" />} tone="emerald" delta={<DeltaPill current={run.kappa_json.agreement_rate} baseline={baseline?.kappa_json.agreement_rate} />} note={<span>Kappa <b className="text-slate-700 tabular-nums">{run.kappa_json.cohen_kappa.toFixed(3)}</b> · 样本 n={run.kappa_json.sample_size}</span>} />
      <KpiCard title="平均耗时" value={latency(run.avg_latency_ms)} icon={<Clock3 className="size-5" />} tone="slate" delta={<DeltaPill current={run.avg_latency_ms} baseline={baseline?.avg_latency_ms} invert scale={1} suffix=" ms" />} note={<span>Prefix Cache 命中率 <b className="text-slate-700">{percent(run.cache_hit_rate)}</b></span>} />
    </div>

    <div className="grid gap-5 xl:grid-cols-[minmax(0,1.75fr)_minmax(300px,0.85fr)]">
      <Card className="overflow-hidden"><div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 p-5"><div><h3 className="font-semibold text-slate-900">CNT 五层串行质量漏斗</h3><p className="mt-1 text-sm text-slate-500">上游失败后下游标记 N/A，宽度表示各层可评样本通过率。</p></div><Badge className="border-indigo-200 bg-indigo-50 text-indigo-700">Serial · Short-circuit</Badge></div><div className="space-y-4 p-5">{serialLayers.map((layer, index) => {
        const metric = funnel[layer.key]; const width = normalizeFunnelBar(metric.pass_rate); const drop = funnel.drop_off[layer.key] ?? 0;
        return <div key={layer.key} className="grid gap-2 sm:grid-cols-[170px_minmax(0,1fr)_140px]"><div><div className="flex items-center gap-2"><span className="font-mono text-sm font-bold text-indigo-700">{layer.label}</span><span className="text-sm font-medium text-slate-700">{layer.description}</span></div>{index < serialLayers.length - 1 && <p className="mt-1 text-xs text-slate-400">第 {index + 1} 层门控</p>}</div><div className="relative h-9 overflow-hidden rounded-lg bg-slate-100"><div className="flex h-full min-w-12 items-center rounded-lg bg-gradient-to-r from-indigo-700 to-indigo-500 px-3 text-sm font-semibold text-white transition-all" style={{ width: `${width}%` }}>{percent(metric.pass_rate)}</div>{drop > 0 && <span className="absolute right-2 top-1/2 -translate-y-1/2 rounded bg-rose-50 px-1.5 py-0.5 text-xs font-medium text-rose-700">↓ {drop} 截断</span>}</div><div className="flex items-center justify-end gap-2 text-xs tabular-nums"><span className="text-emerald-700">P {metric.pass}</span><span className="text-rose-700">F {metric.fail}</span><span className="text-slate-400">N/A {metric.na}</span></div></div>;
      })}</div></Card>
      <Card className={cn("overflow-hidden border-2", red.fail > 0 ? "border-rose-200" : "border-emerald-200")}><div className={cn("p-5", red.fail > 0 ? "bg-rose-50" : "bg-emerald-50")}><div className="flex items-center justify-between"><span className={cn("flex size-11 items-center justify-center rounded-xl bg-white", red.fail > 0 ? "text-rose-700" : "text-emerald-700")}><ShieldAlert className="size-6" /></span>{redGatePassed !== undefined && <Badge variant={redGatePassed ? "success" : "danger"}>RED 门禁{redGatePassed ? "通过" : "未通过"} · 阈值 {percent(redGateMinRate)}</Badge>}</div><h3 className="mt-4 font-semibold text-slate-950">RED（金融合规红线）</h3><p className="mt-1 text-sm leading-6 text-slate-600">并联恒评不短路：无论串行层在哪一层中断，RED 都独立完成合规判定。</p></div><div className="p-5"><div className="flex items-end justify-between"><strong className={cn("text-4xl font-semibold tabular-nums", red.fail > 0 ? "text-rose-700" : "text-emerald-700")}>{percent(red.pass_rate)}</strong><DeltaPill current={red.pass_rate} baseline={baselineFunnel?.RED.pass_rate} /></div><div className="mt-5 flex h-3 overflow-hidden rounded-full bg-slate-100"><div className="bg-emerald-500" style={{ width: `${normalizeFunnelBar(red.pass_rate)}%` }} /><div className="bg-rose-500" style={{ width: `${normalizeFunnelBar(red.fail_rate)}%` }} /></div><div className="mt-3 grid grid-cols-3 gap-2 text-center text-xs"><div className="rounded-lg bg-emerald-50 p-2 text-emerald-700"><b className="block text-base">{red.pass}</b>通过</div><div className="rounded-lg bg-rose-50 p-2 text-rose-700"><b className="block text-base">{red.fail}</b>不通过</div><div className="rounded-lg bg-slate-50 p-2 text-slate-500"><b className="block text-base">{red.na}</b>N/A</div></div></div></Card>
    </div>

    <div className="grid gap-5 lg:grid-cols-2">
      <Card className="p-5"><div className="flex items-center justify-between"><div><h3 className="font-semibold text-slate-900">分域通过率</h3><p className="mt-1 text-sm text-slate-500">黄金数据集四个业务域的端到端表现</p></div><Database className="size-5 text-slate-400" /></div><div className="mt-5 space-y-4">{domainMetricEntries(run.domain_metrics_json).map(([domain, metric]) => <div key={domain}><div className="mb-1.5 flex items-center justify-between gap-4 text-sm"><span className="font-medium text-slate-700">{evalDomainLabel(domain)}</span><span className="text-slate-500 tabular-nums"><b className="text-slate-900">{percent(metric.pass_rate)}</b> · {metric.passed}/{metric.evaluable}</span></div><div className="h-2.5 overflow-hidden rounded-full bg-slate-100"><div className="h-full rounded-full bg-indigo-600" style={{ width: `${normalizeFunnelBar(metric.pass_rate)}%` }} /></div></div>)}{!Object.keys(run.domain_metrics_json).length && <p className="py-8 text-center text-sm text-slate-400">本次运行暂无分域数据</p>}</div></Card>
      <Card className="p-5"><div className="flex items-center justify-between"><div><h3 className="font-semibold text-slate-900">四层失败归因分布</h3><p className="mt-1 text-sm text-slate-500">人工校准后图表与 Kappa 指标会实时刷新</p></div><SlidersHorizontal className="size-5 text-slate-400" /></div><div className="mt-5 flex h-4 overflow-hidden rounded-full bg-slate-100">{rootCauses.map((cause, index) => { const count = run.root_cause_json[cause] ?? 0; const colors = ["bg-sky-500", "bg-violet-500", "bg-amber-500", "bg-rose-500"]; return <div key={cause} className={colors[index]} style={{ width: `${rootTotal ? count / rootTotal * 100 : 0}%` }} title={`${evalRootCauseLabel(cause)}: ${count}`} />; })}</div><div className="mt-5 grid gap-3 sm:grid-cols-2">{rootCauses.map((cause, index) => { const count = run.root_cause_json[cause] ?? 0; const dots = ["bg-sky-500", "bg-violet-500", "bg-amber-500", "bg-rose-500"]; return <div key={cause} className="flex items-center justify-between rounded-lg border border-slate-100 p-3 text-sm"><span className="flex items-center gap-2 text-slate-600"><i className={cn("size-2.5 rounded-full", dots[index])} />{evalRootCauseLabel(cause)}</span><b className="tabular-nums text-slate-900">{count}</b></div>; })}</div>{rootTotal === 0 && <p className="mt-4 text-center text-xs text-slate-400">当前没有已归因的失败用例</p>}</Card>
    </div>
  </div>;
}

function CaseDetailPanel({ item, saving, onClose, onSave, onOpenTrace }: { onOpenTrace?: (traceId: string) => void; item: EvalCaseResultOut; saving: boolean; onClose: () => void; onSave: (humanPass: boolean, rootCause: EvalRootCause | null) => Promise<void> }) {
  const [humanPass, setHumanPass] = useState<boolean>(item.human_overall_pass ?? false);
  const [rootCause, setRootCause] = useState<EvalRootCause | "">(item.root_cause ?? "");
  useEffect(() => { setHumanPass(item.human_overall_pass ?? false); setRootCause(item.root_cause ?? ""); }, [item.id, item.human_overall_pass, item.root_cause]);
  const traceId = item.trace_id;
  const hasRuntime = item.trace_json.length > 0 || item.llm_calls_json.length > 0;
  const promptTokens = item.llm_calls_json.reduce((sum, call) => sum + jsonNumber(call, "prompt_tokens"), 0);
  const completionTokens = item.llm_calls_json.reduce((sum, call) => sum + jsonNumber(call, "completion_tokens"), 0);
  const llmLatency = item.llm_calls_json.reduce((sum, call) => sum + jsonNumber(call, "latency_ms"), 0);
  return <aside className="min-w-0 rounded-2xl border border-slate-200 bg-white shadow-sm xl:sticky xl:top-0 xl:max-h-[calc(100vh-250px)] xl:overflow-y-auto"><div className="sticky top-0 z-10 flex items-start justify-between gap-4 border-b border-slate-100 bg-white/95 p-5 backdrop-blur"><div><div className="flex flex-wrap items-center gap-2"><h3 className="font-semibold text-slate-900">Case Detail & Human Calibration</h3><Badge>{item.case_id}</Badge></div><p className="mt-1 text-sm text-slate-500">{evalDomainLabel(item.domain)} · {roleLabels[item.role] ?? item.role}</p></div><Button variant="ghost" size="icon" onClick={onClose} aria-label="关闭用例详情"><X className="size-4" /></Button></div><div className="space-y-6 p-5">
    {traceId && onOpenTrace && <Button className="w-full bg-indigo-700 hover:bg-indigo-800" onClick={() => onOpenTrace(traceId)}><Activity className="size-4" />查看完整 Trace 原文</Button>}
    <section><p className="text-xs font-semibold uppercase tracking-wider text-slate-400">Query · 时间锚点</p><p className="mt-2 text-sm font-medium leading-6 text-slate-900">{item.query}</p><p className="mt-2 inline-flex rounded-md bg-slate-100 px-2 py-1 font-mono text-xs text-slate-600">{item.query_timestamp}</p></section>
    <section className="grid gap-3 sm:grid-cols-2"><div className="rounded-xl border border-slate-200 p-3"><p className="text-xs text-slate-400">期望路由</p><p className="mt-1 break-all font-mono text-sm font-semibold text-slate-700">{item.expected_route}</p></div><div className={cn("rounded-xl border p-3", item.actual_route === item.expected_route ? "border-emerald-200 bg-emerald-50/50" : "border-amber-200 bg-amber-50/50")}><p className="text-xs text-slate-400">实际路由</p><p className="mt-1 break-all font-mono text-sm font-semibold text-slate-700">{item.actual_route}</p></div></section>
    <section><p className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-400">Agent Reply</p><div className="financial-markdown rounded-xl border border-slate-200 bg-slate-50 p-4"><ReactMarkdown remarkPlugins={[remarkGfm]}>{item.agent_answer || "（无回复）"}</ReactMarkdown></div></section>
    <section><div className="flex flex-wrap gap-1.5">{allLayers.map((layer) => <LayerBadge key={layer} layer={layer} value={item.layers_json[layer]} />)}</div>{item.short_circuit_layer && <p className="mt-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-800">串行漏斗在 <b>{item.short_circuit_layer}</b> 层短路；后续串行层标记 N/A，RED 仍保持并联评测。</p>}</section>
    <section><p className="text-xs font-semibold uppercase tracking-wider text-slate-400">反向验证原文摘录</p>{item.quoted_evidence_json.length ? <div className="mt-2 space-y-2">{item.quoted_evidence_json.map((quote, index) => <blockquote key={`${index}-${quote.slice(0, 20)}`} className="rounded-r-lg border-l-4 border-indigo-300 bg-indigo-50/60 px-4 py-3 text-sm leading-6 text-slate-700">“{quote}”</blockquote>)}</div> : <p className="mt-2 text-sm text-slate-400">未返回可引用原文</p>}</section>
    <section className="rounded-xl border border-slate-200 p-4"><p className="text-xs font-semibold uppercase tracking-wider text-slate-400">Judge 判定理由</p><p className="mt-2 text-sm leading-6 text-slate-700">{item.judge_reason || "未提供判定理由"}</p></section>
    <section><p className="text-xs font-semibold uppercase tracking-wider text-slate-400">确定性规则标记</p>{item.deterministic_flags_json.length ? <div className="mt-2 space-y-2">{item.deterministic_flags_json.map((flag, index) => <pre key={index} className="overflow-x-auto rounded-lg bg-slate-950 p-3 text-xs leading-5 text-slate-200">{JSON.stringify(flag, null, 2)}</pre>)}</div> : <p className="mt-2 text-sm text-slate-400">无确定性规则标记</p>}</section>
    {hasRuntime && <details className="group rounded-xl border border-indigo-200 bg-indigo-50/30"><summary className="flex cursor-pointer list-none items-center justify-between p-4 text-sm font-semibold text-indigo-900"><span className="flex items-center gap-2"><Activity className="size-4" />Trace & LLM 调用摘要</span><ChevronDown className="size-4 transition group-open:rotate-180" /></summary><div className="border-t border-indigo-100 p-4"><div className="grid grid-cols-3 gap-2 text-center text-xs"><div className="rounded-lg bg-white p-2 text-slate-500"><b className="block text-base text-slate-900">{item.trace_json.length}</b>Trace 节点</div><div className="rounded-lg bg-white p-2 text-slate-500"><b className="block text-base text-slate-900">{item.llm_calls_json.length}</b>LLM Calls</div><div className="rounded-lg bg-white p-2 text-slate-500"><b className="block text-base text-slate-900">{latency(llmLatency)}</b>LLM 耗时</div></div><p className="mt-3 text-xs text-slate-500">Prompt {promptTokens.toLocaleString()} tokens · Completion {completionTokens.toLocaleString()} tokens</p>{item.trace_json.length > 0 && <pre className="mt-3 max-h-64 overflow-auto rounded-lg bg-slate-950 p-3 text-xs leading-5 text-slate-200">{JSON.stringify(item.trace_json, null, 2)}</pre>}{item.llm_calls_json.length > 0 && <pre className="mt-3 max-h-64 overflow-auto rounded-lg bg-slate-950 p-3 text-xs leading-5 text-slate-200">{JSON.stringify(item.llm_calls_json, null, 2)}</pre>}</div></details>}
    <section className="rounded-xl border-2 border-indigo-200 bg-indigo-50/40 p-4"><div className="flex items-center gap-2"><ClipboardCheck className="size-5 text-indigo-700" /><h4 className="font-semibold text-slate-900">在线人工复核与归因校准</h4></div><p className="mt-1 text-sm text-slate-500">保存后同步重算父运行的 Cohen's Kappa 与失败归因。</p><div className="mt-4"><p className="mb-2 text-sm font-medium text-slate-700">人工判定</p><div className="grid grid-cols-2 gap-2"><button type="button" onClick={() => setHumanPass(true)} className={cn("rounded-lg border px-3 py-2 text-sm font-semibold", humanPass ? "border-emerald-500 bg-emerald-600 text-white" : "border-slate-200 bg-white text-slate-600")}>通过</button><button type="button" onClick={() => setHumanPass(false)} className={cn("rounded-lg border px-3 py-2 text-sm font-semibold", !humanPass ? "border-rose-500 bg-rose-600 text-white" : "border-slate-200 bg-white text-slate-600")}>不通过</button></div></div><label className="mt-4 block text-sm font-medium text-slate-700">四层根因<select value={rootCause} onChange={(event) => setRootCause(event.target.value as EvalRootCause | "")} className="mt-2 h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm outline-none focus:border-indigo-500"><option value="">待归因 / 不适用</option>{rootCauses.map((cause) => <option key={cause} value={cause}>{evalRootCauseLabel(cause)}</option>)}</select></label><Button disabled={saving} onClick={() => void onSave(humanPass, rootCause || null)} className="mt-4 w-full bg-indigo-700 hover:bg-indigo-800">{saving ? <LoaderCircle className="size-4 animate-spin" /> : <Check className="size-4" />}{saving ? "正在重算父运行指标…" : "保存复核与归因"}</Button></section>
  </div></aside>;
}

function EvalCases({ detail, onRunUpdate, onOpenTrace, initialCaseId }: { onOpenTrace?: (traceId: string) => void; initialCaseId?: number | null; detail: EvalRunDetailOut; onRunUpdate: (detail: EvalRunDetailOut) => void }) {
  const [filter, setFilter] = useState<CaseFilter>("all"); const [domain, setDomain] = useState("all"); const [query, setQuery] = useState(""); const [selectedId, setSelectedId] = useState<number | null>(initialCaseId ?? null); const [saving, setSaving] = useState(false); const [saveError, setSaveError] = useState<string | null>(null);
  useEffect(() => { setSelectedId(initialCaseId ?? null); setFilter("all"); setDomain("all"); setQuery(""); }, [detail.id, initialCaseId]);
  const failedCount = detail.cases.filter((item) => item.overall_pass === false).length; const redCount = detail.cases.filter((item) => item.red_triggered).length;
  const rows = useMemo(() => detail.cases.filter((item) => {
    if (filter === "failed" && item.overall_pass !== false) return false;
    if (filter === "red" && !item.red_triggered) return false;
    if (domain !== "all" && item.domain !== domain) return false;
    const needle = query.trim().toLowerCase(); return !needle || `${item.case_id} ${item.query} ${item.agent_answer}`.toLowerCase().includes(needle);
  }), [detail.cases, domain, filter, query]);
  const selected = detail.cases.find((item) => item.id === selectedId) ?? null;
  async function saveAttribution(humanPass: boolean, rootCause: EvalRootCause | null) {
    if (!selected) return; setSaving(true); setSaveError(null);
    try { const response = await updateEvalCaseAttribution(selected.id, { human_overall_pass: humanPass, root_cause: rootCause }); onRunUpdate({ ...detail, ...response.run, cases: detail.cases.map((item) => item.id === response.case.id ? response.case : item) }); }
    catch (reason) { setSaveError(reason instanceof Error ? reason.message : "人工校准保存失败"); }
    finally { setSaving(false); }
  }
  return <div className={cn("grid min-w-0 gap-5", selected && "xl:grid-cols-[minmax(0,1.55fr)_minmax(380px,0.85fr)]")}><div className="min-w-0 space-y-4"><div className="flex flex-wrap items-center gap-2"><div className="flex flex-wrap gap-2">{([{ id: "all", label: `全部 (${detail.cases.length})` }, { id: "failed", label: `仅看失败 (${failedCount})` }, { id: "red", label: `红线触发 (${redCount})` }] as Array<{ id: CaseFilter; label: string }>).map((item) => <button key={item.id} type="button" onClick={() => setFilter(item.id)} className={cn("rounded-full border px-3 py-1.5 text-sm font-medium", filter === item.id ? item.id === "red" ? "border-rose-600 bg-rose-600 text-white" : "border-indigo-700 bg-indigo-700 text-white" : "border-slate-200 bg-white text-slate-600 hover:border-slate-300")}>{item.label}</button>)}</div><div className="ml-auto flex min-w-0 flex-1 flex-wrap justify-end gap-2"><div className="relative"><select value={domain} onChange={(event) => setDomain(event.target.value)} className="h-10 max-w-[230px] appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm outline-none"><option value="all">全部业务域</option>{domains.map((item) => <option key={item} value={item}>{evalDomainLabel(item)}</option>)}</select><SelectChevron /></div><label className="relative min-w-[220px] max-w-sm flex-1"><Search className="absolute left-3 top-3 size-4 text-slate-400" /><Input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索 Case ID / 提问 / 回复" className="pl-9" /></label></div></div>{saveError && <p className="rounded-xl bg-rose-50 p-3 text-sm text-rose-700">{saveError}</p>}<Card className="overflow-hidden"><div className="overflow-x-auto"><table className="w-full min-w-[1080px] text-left text-sm"><thead className="bg-slate-100 text-slate-500"><tr>{["Case ID", "业务域 / 角色", "提问摘要", "六层判定", "综合结果", "根因标签", "耗时"].map((item) => <th key={item} className="px-4 py-3 font-medium">{item}</th>)}</tr></thead><tbody className="divide-y divide-slate-100">{rows.map((item) => <tr key={item.id} onClick={() => setSelectedId(item.id)} className={cn("cursor-pointer align-top transition hover:bg-indigo-50/50", selectedId === item.id && "bg-indigo-50")}><td className="whitespace-nowrap px-4 py-3 font-mono text-xs font-semibold text-indigo-700">{item.case_id}</td><td className="px-4 py-3"><p className="font-medium text-slate-700">{evalDomainLabel(item.domain)}</p><p className="mt-1 text-xs text-slate-400">{roleLabels[item.role] ?? item.role}</p></td><td className="max-w-xs px-4 py-3 leading-5 text-slate-600">{summary(item.query)}</td><td className="px-4 py-3"><div className="flex gap-1">{allLayers.map((layer) => <LayerBadge key={layer} layer={layer} value={item.layers_json[layer]} />)}</div></td><td className="px-4 py-3"><ResultBadge value={item.overall_pass} />{item.human_overall_pass !== null && <p className="mt-1.5 text-xs text-slate-400">人工：{item.human_overall_pass ? "通过" : "不通过"}</p>}</td><td className="px-4 py-3 text-xs text-slate-600">{evalRootCauseLabel(item.root_cause)}</td><td className="whitespace-nowrap px-4 py-3 font-mono text-xs text-slate-500">{latency(item.latency_ms)}</td></tr>)}</tbody></table></div>{!rows.length && <p className="py-14 text-center text-sm text-slate-400">没有符合当前筛选条件的用例</p>}</Card></div>{selected && <CaseDetailPanel item={selected} saving={saving} onClose={() => setSelectedId(null)} onSave={saveAttribution} onOpenTrace={onOpenTrace} />}</div>;
}

function RubricBrowser({ rubrics }: { rubrics: RubricOut[] }) {
  const [copied, setCopied] = useState<string | null>(null);
  async function copyHash(rubric: RubricOut) { await navigator.clipboard.writeText(rubric.sha256); setCopied(rubric.id); window.setTimeout(() => setCopied(null), 1400); }
  return <div className="grid gap-5 xl:grid-cols-2">{rubrics.map((rubric) => <Card key={rubric.id} className="overflow-hidden"><div className="border-b border-slate-100 bg-slate-50/80 p-5"><div className="flex flex-wrap items-start justify-between gap-3"><div><div className="flex flex-wrap items-center gap-2"><Badge className="border-indigo-200 bg-indigo-50 text-indigo-700">{rubric.version}</Badge><Badge>{evalDomainLabel(rubric.domain)}</Badge></div><h3 className="mt-3 text-lg font-semibold text-slate-900">{rubric.title}</h3><p className="mt-1 font-mono text-xs text-slate-400">{rubric.id}</p></div><button type="button" title={rubric.sha256} onClick={() => void copyHash(rubric)} className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 font-mono text-xs text-slate-600 hover:border-indigo-300 hover:text-indigo-700">{rubric.sha256.slice(0, 12)}…{copied === rubric.id ? <Check className="size-3.5 text-emerald-600" /> : <Copy className="size-3.5" />}</button></div>{rubric.changelog.length > 0 && <div className="mt-4 rounded-lg border border-slate-200 bg-white p-3"><p className="text-xs font-semibold uppercase tracking-wider text-slate-400">Changelog</p><ul className="mt-2 space-y-1 text-sm text-slate-600">{rubric.changelog.map((item, index) => <li key={`${index}-${item}`} className="flex gap-2"><span className="text-indigo-500">•</span><span>{item}</span></li>)}</ul></div>}</div><div className="financial-markdown max-h-[620px] overflow-y-auto p-5"><ReactMarkdown remarkPlugins={[remarkGfm]}>{rubric.content}</ReactMarkdown></div></Card>)}{!rubrics.length && <Card className="col-span-full border-dashed py-16 text-center text-sm text-slate-400">暂无 Rubric 规范</Card>}</div>;
}

const runStatusMeta: Record<EvalRunStatus, { label: string; variant: "default" | "info" | "warning" | "success" | "danger" }> = {
  queued: { label: "排队中", variant: "info" },
  running: { label: "异步评测中", variant: "warning" },
  completed: { label: "已完成", variant: "success" },
  failed: { label: "异常中断", variant: "danger" },
  cancelled: { label: "已中止", variant: "default" },
};

function NewRunPanel({ open, submitting, defaultConcurrency, onClose, onSubmit }: { open: boolean; submitting: boolean; defaultConcurrency?: number; onClose: () => void; onSubmit: (input: NewRunInput) => Promise<void> }) {
  const [name, setName] = useState("M5-S2 异步并发评测"); const [preset, setPreset] = useState<RunPreset>("v2-full-agent"); const [mode, setMode] = useState<EvalMode>("offline_replay"); const [domain, setDomain] = useState("all"); const [limit, setLimit] = useState(30); const [concurrency, setConcurrency] = useState("");
  if (!open) return null;
  function changePreset(value: RunPreset) { setPreset(value); if (value === "v2-live-qwen") { setMode("live_qwen"); setLimit(8); } else { setMode("offline_replay"); setLimit(30); } }
  function changeMode(value: EvalMode) { setMode(value); setLimit(value === "live_qwen" ? 8 : 30); if (value === "live_qwen" && preset !== "v2-live-qwen") setPreset("v2-live-qwen"); if (value === "offline_replay" && preset === "v2-live-qwen") setPreset("v2-full-agent"); }
  return <Card className="border-indigo-200 shadow-md"><div className="flex items-start justify-between gap-4 border-b border-slate-100 p-5"><div><h3 className="font-semibold text-slate-900">发起新评测</h3><p className="mt-1 text-sm text-slate-500">在线模式默认走后台异步队列 + 并发门禁控流 + SSE 实时进度条，不再阻塞超时。</p></div><Button variant="ghost" size="icon" onClick={onClose} disabled={submitting}><X className="size-4" /></Button></div><form className="grid gap-4 p-5 md:grid-cols-2 xl:grid-cols-6" onSubmit={(event) => { event.preventDefault(); void onSubmit({ name, preset, mode, domain, limit, concurrency: concurrency === "" ? undefined : Number(concurrency) }); }}><label className="text-sm font-medium text-slate-700">Run Name<Input required maxLength={200} value={name} onChange={(event) => setName(event.target.value)} className="mt-2" /></label><label className="text-sm font-medium text-slate-700">Version Tag<div className="relative mt-2"><select value={preset} onChange={(event) => changePreset(event.target.value as RunPreset)} className="h-10 w-full appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm outline-none"><option value="v2-full-agent">v2-full-agent</option><option value="v1-baseline">v1-baseline</option><option value="v2-live-qwen">v2-live-qwen</option></select><SelectChevron /></div></label><label className="text-sm font-medium text-slate-700">Mode<div className="relative mt-2"><select value={mode} onChange={(event) => changeMode(event.target.value as EvalMode)} className="h-10 w-full appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm outline-none"><option value="offline_replay">offline_replay · 离线回归</option><option value="live_qwen">live_qwen · 异步在线实测</option></select><SelectChevron /></div></label><label className="text-sm font-medium text-slate-700">Domain Filter<div className="relative mt-2"><select value={domain} onChange={(event) => setDomain(event.target.value)} className="h-10 w-full appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm outline-none"><option value="all">全部</option>{domains.map((item) => <option key={item} value={item}>{item}</option>)}</select><SelectChevron /></div></label><label className="text-sm font-medium text-slate-700">Limit / 并发门禁<div className="mt-2 grid grid-cols-2 gap-2"><Input type="number" min={1} max={200} value={limit} onChange={(event) => setLimit(Math.min(200, Math.max(1, Number(event.target.value))))} title="用例数上限" /><Input type="number" min={1} max={16} value={concurrency} onChange={(event) => setConcurrency(event.target.value)} placeholder={defaultConcurrency === undefined ? "默认策略值" : `默认 ${defaultConcurrency}`} title="最大并发度 (1~16)，留空使用默认策略值" /></div></label><div className="flex items-end"><Button type="submit" disabled={submitting || !name.trim()} className="h-10 w-full bg-indigo-700 hover:bg-indigo-800">{submitting ? <LoaderCircle className="size-4 animate-spin" /> : <Play className="size-4" />}{submitting ? "正在入队…" : "提交评测"}</Button></div></form></Card>;
}

export function EvalDashboardPage({ defaultConcurrency, onOpenTrace, linkedCase, datasetSelected }: {
  defaultConcurrency?: number;
  onOpenTrace?: (traceId: string) => void;
  datasetSelected?: boolean;
  linkedCase?: { runId: number; caseResultId: number | null };
}) {
  const [tab, setTab] = useState<DashboardTab>(datasetSelected ? "dataset" : linkedCase ? "cases" : "overview"); const [runs, setRuns] = useState<EvalRunOut[]>([]); const [rubrics, setRubrics] = useState<RubricOut[]>([]); const [dataset, setDataset] = useState<EvalDatasetOut | null>(null); const [activeRunId, setActiveRunId] = useState<number | null>(linkedCase?.runId ?? null); const [baselineId, setBaselineId] = useState<number | null>(null); const [detail, setDetail] = useState<EvalRunDetailOut | null>(null); const [loading, setLoading] = useState(true); const [detailLoading, setDetailLoading] = useState(Boolean(linkedCase)); const [error, setError] = useState<string | null>(null); const [newRunOpen, setNewRunOpen] = useState(false); const [submitting, setSubmitting] = useState(false); const [actionBusy, setActionBusy] = useState(false); const [liveEvent, setLiveEvent] = useState<EvalProgressEvent | null>(null);
  const selectedRunId = useRef<number | null>(linkedCase?.runId ?? null);
  const detailRequest = useRef(0);

  const selectRun = useCallback((id: number | null) => {
    if (selectedRunId.current === id) return;
    selectedRunId.current = id;
    detailRequest.current += 1;
    setActiveRunId(id);
    setDetail(null);
    setLiveEvent(null);
    setDetailLoading(id !== null);
  }, []);
  const loadRunDetail = useCallback(async (id: number) => {
    if (selectedRunId.current !== id) return;
    const sequence = ++detailRequest.current;
    const isCurrent = () => selectedRunId.current === id && detailRequest.current === sequence;
    try {
      const fresh = await getEvalRun(id);
      if (!isCurrent()) return;
      setDetail(fresh);
      setRuns((previous) => previous.map((run) => run.id === fresh.id ? fresh : run));
    } catch (reason) {
      if (isCurrent()) setError(reason instanceof Error ? reason.message : "??????????");
    } finally {
      if (isCurrent()) setDetailLoading(false);
    }
  }, []);
  async function refreshDataset() {
    setDataset(await getEvalDataset({ include_inactive: true }));
  }
  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [nextRuns, nextRubrics, nextDataset] = await Promise.all([listEvalRuns(), listEvalRubrics(), getEvalDataset({ include_inactive: true })]);
      setRuns(nextRuns);
      setRubrics(nextRubrics);
      setDataset(nextDataset);
      if (selectedRunId.current !== linkedCase?.runId && !nextRuns.some((run) => run.id === selectedRunId.current)) selectRun(nextRuns[0]?.id ?? null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "????????");
    } finally {
      setLoading(false);
    }
  }, [linkedCase?.runId, selectRun]);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    if (activeRunId !== null) void loadRunDetail(activeRunId);
    return () => { detailRequest.current += 1; };
  }, [activeRunId, loadRunDetail]);
  const activeRun = runs.find((run) => run.id === activeRunId) ?? detail;
  const promptVersions = promptVersionPairs(activeRun?.prompt_versions_json);
  const activeStatus = activeRun?.status ?? "completed";
  useEffect(() => {
    if (activeRunId == null || (activeStatus !== "queued" && activeStatus !== "running")) return;
    const controller = new AbortController();
    void subscribeEvalEvents(
      activeRunId,
      (evt) => {
        if (controller.signal.aborted || selectedRunId.current !== evt.run_id) return;
        setLiveEvent(evt);
        setRuns((prev) =>
          prev.map((run) =>
            run.id === evt.run_id
              ? {
                  ...run,
                  status: evt.status,
                  total_cases: evt.total_cases,
                  completed_cases: evt.completed_cases,
                  failed_cases: evt.failed_cases,
                  overall_pass_rate: evt.overall_pass_rate,
                  avg_latency_ms: evt.avg_latency_ms,
                  cache_hit_rate: evt.cache_hit_rate,
                  error_message: evt.error_message ?? null,
                }
              : run,
          ),
        );
        if (evt.event === "case_completed" || evt.status === "completed" || evt.status === "failed" || evt.status === "cancelled") {
          void loadRunDetail(evt.run_id);
        }
      },
      controller.signal,
    );
    return () => controller.abort();
  }, [activeRunId, activeStatus, loadRunDetail]);
  const autoBaselineId = activeRun?.version_tag.startsWith("v2") ? runs.find((run) => run.version_tag === "v1-baseline" && run.id !== activeRun.id)?.id ?? null : null;
  useEffect(() => { setBaselineId(autoBaselineId); }, [activeRun?.id, activeRun?.version_tag, autoBaselineId]);
  const baseline = runs.find((run) => run.id === baselineId) ?? null;
  function applyRunUpdate(next: EvalRunDetailOut) {
    if (selectedRunId.current === next.id) {
      detailRequest.current += 1;
      setDetailLoading(false);
      setDetail(next);
    }
    setRuns((current) => current.map((run) => run.id === next.id ? next : run)); }
  async function submitRun(input: NewRunInput) {
    setSubmitting(true); setError(null);
    try {
      const created = await createEvalRun({ name: input.name.trim(), version_tag: input.preset === "v1-baseline" ? "v1-baseline" : "v2-full-agent", mode: input.mode, domain_filter: input.domain === "all" ? null : input.domain, limit: input.limit, concurrency: input.concurrency });
      setRuns((current) => [created, ...current.filter((run) => run.id !== created.id)]); selectRun(created.id); setDetail(created); setNewRunOpen(false); setTab("overview");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "发起评测失败"); }
    finally { setSubmitting(false); }
  }
  async function handleCancelRun() {
    if (!activeRun) return;
    setActionBusy(true); setError(null);
    try {
      const updated = await cancelEvalRun(activeRun.id);
      setRuns((current) => current.map((run) => (run.id === updated.id ? updated : run)));
      setDetail((current) => (current && current.id === updated.id ? { ...current, ...updated } : current));
    } catch (reason) { setError(reason instanceof Error ? reason.message : "中止评测失败"); }
    finally { setActionBusy(false); }
  }
  async function handleRerunFailed() {
    if (!activeRun) return;
    setActionBusy(true); setError(null);
    try {
      const child = await rerunFailedEvalCases(activeRun.id, { concurrency: Math.max(2, activeRun.concurrency || 4) });
      setRuns((current) => [child, ...current.filter((run) => run.id !== child.id)]);
      selectRun(child.id);
      setDetail(child);
      setTab("overview");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "发起失败补跑失败"); }
    finally { setActionBusy(false); }
  }
  const failedForRerun = activeRun ? Math.max(activeRun.failed_cases, detail?.cases.filter((c) => c.overall_pass !== true).length ?? 0) + Math.max(0, activeRun.total_cases - activeRun.completed_cases) : 0;
  const canRerunFailed = Boolean(activeRun && (activeRun.status === "completed" || activeRun.status === "failed" || activeRun.status === "cancelled") && failedForRerun > 0);
  const progressPct = activeRun && activeRun.total_cases > 0 ? Math.min(100, Math.round((activeRun.completed_cases / activeRun.total_cases) * 100)) : 0;
  return <section className="min-h-0 flex-1 overflow-y-auto bg-slate-50 p-4 sm:p-6 xl:p-8"><div className="mx-auto max-w-[1680px] space-y-5"><div className="flex flex-wrap items-start justify-between gap-4"><div><div className="flex flex-wrap items-center gap-2"><h2 className="text-xl font-semibold text-slate-950">CNT+RED Eval Dashboard</h2><Badge className="border-indigo-200 bg-indigo-50 text-indigo-700">S2 Async</Badge>{dataset && <Badge>{dataset.total} 条黄金用例</Badge>}</div><p className="mt-1 text-sm text-slate-500">工业级六层评测、有界并发异步调度、SSE 实时进度与失败用例精准补跑。</p></div><div className="flex flex-wrap gap-2">{canRerunFailed && <Button variant="outline" disabled={actionBusy} onClick={() => void handleRerunFailed()} className="border-amber-300 bg-amber-50 text-amber-800 hover:bg-amber-100"><RotateCcw className="size-4" />仅补跑失败用例 ({failedForRerun})</Button>}<Button variant="outline" onClick={() => { void load(); if (activeRunId !== null) void loadRunDetail(activeRunId); }} disabled={loading}><RefreshCw className={cn("size-4", loading && "animate-spin")} />刷新</Button><Button onClick={() => setNewRunOpen((value) => !value)} className="bg-indigo-700 hover:bg-indigo-800"><Play className="size-4" />发起新评测</Button></div></div>
    <NewRunPanel open={newRunOpen} submitting={submitting} defaultConcurrency={defaultConcurrency} onClose={() => setNewRunOpen(false)} onSubmit={submitRun} />
    {error && <div className="flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-700"><AlertTriangle className="mt-0.5 size-4 shrink-0" /><span>{error}</span></div>}
    {activeRun && (activeRun.status === "queued" || activeRun.status === "running") && (
      <Card className="border-indigo-200 bg-indigo-50/60 p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <LoaderCircle className="size-5 animate-spin text-indigo-700" />
            <h3 className="font-semibold text-indigo-950">{activeRun.name}</h3>
            <Badge variant={runStatusMeta[activeRun.status].variant}>{runStatusMeta[activeRun.status].label}</Badge>
            <Badge>并发门禁 ×{activeRun.concurrency}</Badge>
            <span className="text-sm font-medium text-indigo-800 tabular-nums">进度 {activeRun.completed_cases} / {activeRun.total_cases}（{progressPct}%）</span>
          </div>
          <Button size="sm" variant="danger" disabled={actionBusy} onClick={() => void handleCancelRun()}><Square className="size-3.5" />中止评测</Button>
        </div>
        <div className="mt-3 h-2.5 overflow-hidden rounded-full bg-indigo-100"><div className="h-full rounded-full bg-indigo-600 transition-all duration-300" style={{ width: `${progressPct}%` }} /></div>
        {liveEvent?.latest_case && (
          <p className="mt-2.5 text-xs text-indigo-700">最新完成：<b className="font-mono">{liveEvent.latest_case.case_id}</b>（{evalDomainLabel(liveEvent.latest_case.domain)}）· {liveEvent.latest_case.overall_pass ? "通过" : "BadCase"} · {latency(liveEvent.latest_case.latency_ms)}</p>
        )}
      </Card>
    )}
    {tab !== "dataset" && <Card className="p-4"><div className="grid gap-4 xl:grid-cols-[minmax(320px,1.4fr)_minmax(280px,1fr)_auto]"><label className="text-sm font-medium text-slate-600">Active EvalRun<div className="relative mt-2"><select value={activeRunId ?? ""} onChange={(event) => selectRun(event.target.value ? Number(event.target.value) : null)} disabled={!runs.length} className="h-11 w-full appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm text-slate-800 outline-none focus:border-indigo-500"><option value="">选择评测运行</option>{runs.map((run) => <option key={run.id} value={run.id}>[{runStatusMeta[run.status]?.label ?? run.status}] {run.name} · {run.version_tag} · {percent(run.overall_pass_rate)} · {dateTime(run.created_at)}</option>)}</select><SelectChevron /></div></label><label className="text-sm font-medium text-slate-600">对比基准版本（可选）<div className="relative mt-2"><select value={baselineId ?? ""} onChange={(event) => setBaselineId(event.target.value ? Number(event.target.value) : null)} disabled={!activeRun} className="h-11 w-full appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm text-slate-800 outline-none focus:border-indigo-500"><option value="">不对比</option>{runs.filter((run) => run.id !== activeRunId).map((run) => <option key={run.id} value={run.id}>{run.name} · {run.version_tag} · {percent(run.overall_pass_rate)}</option>)}</select><SelectChevron /></div></label><div className="flex items-end gap-3 pb-1 text-xs text-slate-500">{activeRun && <><Badge variant={runStatusMeta[activeRun.status]?.variant ?? "default"}>{runStatusMeta[activeRun.status]?.label ?? activeRun.status}</Badge><span>{activeRun.mode === "live_qwen" ? `在线实测 · 并发 ×${activeRun.concurrency}` : "离线回放"}{activeRun.parent_run_id ? ` · 继承 Run #${activeRun.parent_run_id}` : ""}<br />Rubric {activeRun.rubric_version} · {activeRun.rubric_sha256.slice(0, 10)}…</span></>}</div></div>
      {promptVersions.length > 0 && <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-3">
        <span className="text-xs font-medium text-slate-500">Prompt 快照</span>
        {promptVersions.map(([name, version]) => <Badge key={name} variant="info" className="font-mono">{formatPromptVersionTag(name, version)}</Badge>)}
      </div>}
    </Card>}
    <nav className="flex gap-1 overflow-x-auto rounded-xl border border-slate-200 bg-white p-1.5 shadow-sm">{dashboardTabs.map((item) => <button key={item.id} type="button" onClick={() => setTab(item.id)} className={cn("shrink-0 rounded-lg px-4 py-2.5 text-sm font-medium transition", tab === item.id ? "bg-slate-900 text-white shadow-sm" : "text-slate-600 hover:bg-slate-100")}>{item.label}</button>)}</nav>
    {loading ? <LoadingState /> : tab === "dataset" ? <EvalDatasetManager dataset={dataset} refresh={refreshDataset} onOpenTrace={onOpenTrace} />
      : !activeRun && tab !== "rubrics" ? <EmptyRunState onCreate={() => setNewRunOpen(true)} /> : <>{detailLoading && tab === "cases" ? <LoadingState /> : tab === "overview" && activeRun ? <EvalOverview run={activeRun} baseline={baseline} /> : tab === "cases" && detail ? <EvalCases detail={detail} onRunUpdate={applyRunUpdate} onOpenTrace={onOpenTrace}
      initialCaseId={linkedCase?.runId === detail.id ? linkedCase.caseResultId : null} /> : tab === "rubrics" ? <RubricBrowser rubrics={rubrics} /> : null}</>}
    <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 py-4 text-xs text-slate-400"><span>FinAgent V2 · CNT+RED Evaluation Control Plane</span><span>{dataset ? Object.entries(dataset.by_domain).map(([domain, count]) => `${evalDomainLabel(domain)} ${count}`).join(" · ") : ""}</span></footer>
  </div></section>;
}
