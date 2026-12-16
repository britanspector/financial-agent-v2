import { useEffect, useMemo, useState } from "react";
import { Database, X } from "lucide-react";
import { AddToDatasetModal } from "@/components/AddToDatasetModal";
import { BudgetLatencyPanel } from "@/components/BudgetLatencyPanel";
import { TraceGraphPanel } from "@/components/TraceGraphPanel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatEvidenceBusinessSummary } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { useChatStore, type DrawerTab } from "@/stores/useChatStore";
import type { Evidence } from "@/types/api";

export function EvidenceCard({ id, evidence, active, isDeveloperMode, anchorId }: {
  id: string; evidence: Evidence; active?: boolean; isDeveloperMode?: boolean; anchorId?: string;
}) {
  const [raw, setRaw] = useState(false);
  const summary = formatEvidenceBusinessSummary(evidence);
  return (
    <article id={anchorId} className={cn("scroll-mt-4 rounded-xl border bg-white p-4 transition", active ? "border-teal-500 ring-2 ring-teal-100" : "border-slate-200")}>
      <div className="mb-3 flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2"><span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-teal-50 text-xs font-bold text-teal-700">{id}</span><span className="truncate text-sm font-semibold text-slate-800">{summary.title}</span></div>
        <Badge variant={evidence.kind === "rag_chunk" ? "info" : "default"}>{summary.sourceLabel}</Badge>
      </div>
      {isDeveloperMode && <div className="mb-3 inline-flex rounded-lg bg-slate-100 p-0.5 text-xs"><button type="button" onClick={() => setRaw(false)} className={cn("rounded-md px-2 py-1", !raw && "bg-white font-medium shadow-sm")}>业务卡片</button><button type="button" onClick={() => setRaw(true)} className={cn("rounded-md px-2 py-1", raw && "bg-white font-medium shadow-sm")}>原始 JSON</button></div>}
      {raw && isDeveloperMode ? <pre className="max-h-80 overflow-auto rounded-lg bg-slate-950 p-3 text-xs leading-5 text-slate-200">{JSON.stringify(evidence, null, 2)}</pre> : <>
        {summary.metadata?.length ? <div className="mb-3 flex flex-wrap gap-1.5">{summary.metadata.map((item) => <Badge key={item}>{item}</Badge>)}</div> : null}
        {summary.rows.length > 0 && <dl className="grid gap-x-4 gap-y-2 sm:grid-cols-2">{summary.rows.map((item) => <div key={item.label} className="border-b border-slate-100 pb-2"><dt className="text-xs text-slate-400">{item.label}</dt><dd className="mt-0.5 break-words text-sm font-medium text-slate-700">{item.value}</dd></div>)}</dl>}
        {summary.excerpt && <p className="rounded-lg bg-slate-50 p-3 text-sm leading-6 text-slate-600">{summary.excerpt}</p>}
        {!summary.rows.length && !summary.excerpt && <p className="text-sm text-slate-400">该证据暂无可展示的业务摘要</p>}
      </>}
    </article>
  );
}

export function InspectorDrawer({ isDeveloperMode, onOpenTrace, onOpenDataset }: {
  isDeveloperMode: boolean;
  onOpenTrace?: (traceId: string) => void;
  onOpenDataset?: () => void;
}) {
  const [curationTraceId, setCurationTraceId] = useState<string>();
  const { drawerTab, setDrawer, messages, selectedMessageId, activeEvidenceId } = useChatStore();
  const selected = useMemo(() => {
    const assistant = messages.filter((message) => message.role === "assistant");
    return assistant.find((message) => message.id === selectedMessageId) ?? assistant.at(-1);
  }, [messages, selectedMessageId]);
  const metadata = selected?.metadata_json;
  const evidence = Object.entries(metadata?.evidence ?? {}).sort(([a], [b]) => Number(a.slice(1)) - Number(b.slice(1)));
  const traceId = metadata?.trace_id;
  const activeTab: DrawerTab = isDeveloperMode ? drawerTab : "evidence";

  useEffect(() => {
    if (activeTab === "evidence" && activeEvidenceId) requestAnimationFrame(() => document.getElementById(`inspector-${activeEvidenceId}`)?.scrollIntoView({ behavior: "smooth", block: "center" }));
  }, [activeTab, activeEvidenceId, selected?.id]);

  return (
    <aside className={cn("flex min-h-0 shrink-0 flex-col border-l border-slate-200 bg-slate-50", isDeveloperMode ? "w-[460px] xl:w-[500px]" : "w-[380px]")}>
      <div className="flex items-center justify-between border-b border-slate-200 bg-white px-4 py-3"><div><h2 className="text-sm font-semibold text-slate-800">{isDeveloperMode ? "Inspector" : "证据溯源"}</h2><p className="text-xs text-slate-400">{isDeveloperMode ? "业务证据与运行观测" : "查看结论所依据的业务数据与规则"}</p></div><Button variant="ghost" size="icon" aria-label="关闭检查器" onClick={() => setDrawer(false)}><X className="size-4" /></Button></div>
      {isDeveloperMode && traceId && <div className="flex flex-wrap gap-2 border-b border-slate-100 bg-white px-4 py-2">
        {onOpenTrace && <Button size="sm" variant="outline" onClick={() => onOpenTrace(traceId)}>查看完整 Trace</Button>}
        <Button size="sm" variant="outline" onClick={() => setCurationTraceId(traceId)}>沉淀为评测用例</Button>
      </div>}
      {isDeveloperMode && <div className="grid grid-cols-3 border-b border-slate-200 bg-white px-2 pt-1">{([{ id: "evidence", label: "证据溯源" }, { id: "graph", label: "执行状态图" }, { id: "budget", label: "预算与耗时分析" }] as const).map((tab) => <button key={tab.id} type="button" onClick={() => setDrawer(true, tab.id)} className={cn("border-b-2 px-1 py-2.5 text-xs font-medium transition", activeTab === tab.id ? "border-teal-600 text-teal-700" : "border-transparent text-slate-500 hover:text-slate-800")}>{tab.label}</button>)}</div>}
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {activeTab === "evidence" && <div className="space-y-3"><div className="mb-4 flex items-center justify-between"><p className="text-xs text-slate-500">{selected ? `消息 #${selected.id}` : "尚未选择回答"}</p><Badge>{evidence.length} 条证据</Badge></div>
          {evidence.length ? evidence.map(([id, item]) => <EvidenceCard key={id} id={id} anchorId={`inspector-${id}`} evidence={item} active={activeEvidenceId === id} isDeveloperMode={isDeveloperMode} />) : <div className="rounded-xl border border-dashed border-slate-300 px-5 py-10 text-center text-sm text-slate-400"><Database className="mx-auto mb-2 size-6" />选择一条已完成的回答查看证据</div>}
        </div>}
        {activeTab === "graph" && isDeveloperMode && <TraceGraphPanel metadata={metadata} />}
        {activeTab === "budget" && isDeveloperMode && <BudgetLatencyPanel metadata={metadata} />}
      </div>
      {isDeveloperMode && curationTraceId && <AddToDatasetModal traceId={curationTraceId}
        onClose={() => setCurationTraceId(undefined)} onOpenDataset={onOpenDataset} />}
    </aside>
  );
}
