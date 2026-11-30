import { useEffect, useMemo, useState } from "react";
import { Braces, Database, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatEvidenceBusinessSummary } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { useChatStore, type DrawerTab } from "@/stores/useChatStore";
import type { Evidence } from "@/types/api";

function EvidenceCard({ id, evidence, active, isDeveloperMode }: { id: string; evidence: Evidence; active: boolean; isDeveloperMode: boolean }) {
  const [raw, setRaw] = useState(false);
  const summary = formatEvidenceBusinessSummary(evidence);
  return (
    <article id={`inspector-${id}`} className={cn("scroll-mt-4 rounded-xl border bg-white p-4 transition", active ? "border-teal-500 ring-2 ring-teal-100" : "border-slate-200")}>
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

export function InspectorDrawer({ isDeveloperMode }: { isDeveloperMode: boolean }) {
  const { drawerTab, setDrawer, messages, selectedMessageId, activeEvidenceId } = useChatStore();
  const selected = useMemo(() => {
    const assistant = messages.filter((message) => message.role === "assistant");
    return assistant.find((message) => message.id === selectedMessageId) ?? assistant.at(-1);
  }, [messages, selectedMessageId]);
  const metadata = selected?.metadata_json;
  const evidence = Object.entries(metadata?.evidence ?? {}).sort(([a], [b]) => Number(a.slice(1)) - Number(b.slice(1)));
  const activeTab: DrawerTab = isDeveloperMode ? drawerTab : "evidence";

  useEffect(() => {
    if (activeTab === "evidence" && activeEvidenceId) requestAnimationFrame(() => document.getElementById(`inspector-${activeEvidenceId}`)?.scrollIntoView({ behavior: "smooth", block: "center" }));
  }, [activeTab, activeEvidenceId, selected?.id]);

  return (
    <aside className="flex min-h-0 w-[390px] shrink-0 flex-col border-l border-slate-200 bg-slate-50">
      <div className="flex items-center justify-between border-b border-slate-200 bg-white px-4 py-3"><div><h2 className="text-sm font-semibold text-slate-800">{isDeveloperMode ? "Inspector" : "证据溯源"}</h2><p className="text-xs text-slate-400">{isDeveloperMode ? "业务证据与运行观测" : "查看结论所依据的业务数据与规则"}</p></div><Button variant="ghost" size="icon" aria-label="关闭检查器" onClick={() => setDrawer(false)}><X className="size-4" /></Button></div>
      {isDeveloperMode && <div className="grid grid-cols-2 border-b border-slate-200 bg-white px-2 pt-1">{([{ id: "evidence", label: "证据溯源" }, { id: "trace", label: "Trace 观测" }] as const).map((tab) => <button key={tab.id} type="button" onClick={() => setDrawer(true, tab.id)} className={cn("border-b-2 px-2 py-2.5 text-xs font-medium transition", activeTab === tab.id ? "border-teal-600 text-teal-700" : "border-transparent text-slate-500 hover:text-slate-800")}>{tab.label}</button>)}</div>}
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {activeTab === "evidence" && <div className="space-y-3"><div className="mb-4 flex items-center justify-between"><p className="text-xs text-slate-500">{selected ? `消息 #${selected.id}` : "尚未选择回答"}</p><Badge>{evidence.length} 条证据</Badge></div>
          {evidence.length ? evidence.map(([id, item]) => <EvidenceCard key={id} id={id} evidence={item} active={activeEvidenceId === id} isDeveloperMode={isDeveloperMode} />) : <div className="rounded-xl border border-dashed border-slate-300 px-5 py-10 text-center text-sm text-slate-400"><Database className="mx-auto mb-2 size-6" />选择一条已完成的回答查看证据</div>}
        </div>}
        {activeTab === "trace" && isDeveloperMode && <div className="space-y-4">
          <div className="grid grid-cols-2 gap-2">{[["Prompt", metadata?.usage?.prompt_tokens], ["Completion", metadata?.usage?.completion_tokens], ["Cached", metadata?.usage?.cached_tokens], ["Latency", metadata?.usage?.latency_ms !== undefined ? `${metadata.usage.latency_ms} ms` : undefined]].map(([label, value]) => <div key={String(label)} className="rounded-lg border border-slate-200 bg-white p-3"><p className="text-xs text-slate-400">{label}</p><p className="mt-1 font-mono text-sm font-semibold text-slate-700">{String(value ?? "-")}</p></div>)}</div>
          <div className="overflow-hidden rounded-xl border border-slate-200 bg-white"><table className="w-full text-left text-xs"><thead className="bg-slate-100 text-slate-500"><tr><th className="px-3 py-2 font-medium">节点</th><th className="px-3 py-2 font-medium">耗时</th><th className="px-3 py-2 font-medium">摘要</th></tr></thead><tbody className="divide-y divide-slate-100">{(metadata?.trace ?? []).map((node, index) => <tr key={`${node.node}-${index}`}><td className="px-3 py-2.5 font-medium text-slate-700">{node.node}</td><td className="px-3 py-2.5 font-mono text-slate-500">{node.duration_ms ?? "-"} ms</td><td className="max-w-[145px] truncate px-3 py-2.5 text-slate-500" title={JSON.stringify(node)}>{node.decision ?? node.route ?? (node.error ? "error" : "done")}</td></tr>)}{!metadata?.trace?.length && <tr><td colSpan={3} className="px-3 py-8 text-center text-slate-400">暂无 Trace 数据</td></tr>}</tbody></table></div>
          <div className="rounded-xl border border-slate-200 bg-white p-4"><h3 className="mb-2 flex items-center gap-2 text-sm font-semibold text-slate-700"><Braces className="size-4" />Guard Flags</h3>{metadata?.guard_flags?.length ? <pre className="overflow-auto text-xs text-amber-700">{JSON.stringify(metadata.guard_flags, null, 2)}</pre> : <p className="text-sm text-emerald-700">未触发合规红线</p>}</div>
        </div>}
      </div>
    </aside>
  );
}
