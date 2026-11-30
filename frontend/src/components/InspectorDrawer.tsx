import { useEffect, useMemo, useState } from "react";
import { Braces, Database, FileText, RefreshCw, ShieldAlert, X } from "lucide-react";
import { apiFetch } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatStore, type DrawerTab } from "@/stores/useChatStore";
import type { AuditLog, Evidence, PolicyDecision } from "@/types/api";

const tabs: Array<{ id: DrawerTab; label: string }> = [
  { id: "evidence", label: "证据溯源" },
  { id: "trace", label: "Trace 观测" },
  { id: "audit", label: "审计日志" },
];

function decisionVariant(decision: PolicyDecision | null) {
  if (decision === "ALLOW") return "success" as const;
  if (decision === "REQUIRE_APPROVAL") return "warning" as const;
  if (decision === "DENY") return "danger" as const;
  return "default" as const;
}

function EvidenceCard({ id, evidence, active }: { id: string; evidence: Evidence; active: boolean }) {
  const isRag = evidence.kind === "rag_chunk";
  const sourceType = isRag ? evidence.metadata.source_type : undefined;
  return (
    <article id={`inspector-${id}`} className={cn("scroll-mt-4 rounded-xl border bg-white p-4 transition", active ? "border-teal-500 ring-2 ring-teal-100" : "border-slate-200")}>
      <div className="mb-3 flex items-start justify-between gap-2">
        <div className="flex items-center gap-2"><span className="flex size-7 items-center justify-center rounded-lg bg-teal-50 text-xs font-bold text-teal-700">{id}</span><span className="text-sm font-semibold text-slate-800">{isRag ? evidence.title || "知识片段" : evidence.tool_name || "工具结果"}</span></div>
        <Badge variant={isRag ? "info" : "default"}>{isRag ? String(sourceType ?? "rag_chunk") : "tool_result"}</Badge>
      </div>
      {isRag ? <>
        <div className="mb-2 flex flex-wrap gap-2 font-mono text-xs text-slate-400"><span>chunk: {String(evidence.chunk_id ?? "-")}</span>{evidence.tool_name && <span>· {evidence.tool_name}</span>}</div>
        <p className="whitespace-pre-wrap text-sm leading-6 text-slate-600">{evidence.content || "暂无片段正文"}</p>
      </> : <>
        <p className="mb-2 text-xs text-slate-500">任务 {evidence.task_id ?? "-"} · {evidence.tool_name ?? "unknown"}</p>
        <details className="group rounded-lg bg-slate-50">
          <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2 text-xs font-medium text-slate-600"><Braces className="size-3.5" />查看结构化 JSON</summary>
          <pre className="max-h-64 overflow-auto border-t border-slate-200 p-3 text-xs leading-5 text-slate-600">{JSON.stringify(evidence.content, null, 2)}</pre>
        </details>
      </>}
    </article>
  );
}

export function InspectorDrawer() {
  const user = useAuthStore((state) => state.user);
  const { drawerTab, setDrawer, messages, selectedMessageId, activeEvidenceId } = useChatStore();
  const [auditLogs, setAuditLogs] = useState<AuditLog[]>([]);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState<string | null>(null);

  const selected = useMemo(() => {
    const assistant = messages.filter((message) => message.role === "assistant");
    return assistant.find((message) => message.id === selectedMessageId) ?? assistant.at(-1);
  }, [messages, selectedMessageId]);
  const metadata = selected?.metadata_json;
  const evidence = Object.entries(metadata?.evidence ?? {}).sort(([a], [b]) => Number(a.slice(1)) - Number(b.slice(1)));

  async function loadAudit() {
    if (!user || !["compliance", "admin"].includes(user.role)) return;
    setAuditLoading(true);
    setAuditError(null);
    try {
      setAuditLogs(await apiFetch<AuditLog[]>("/api/audit-logs"));
    } catch (error) {
      setAuditError(error instanceof Error ? error.message : "审计日志加载失败");
    } finally {
      setAuditLoading(false);
    }
  }

  useEffect(() => { if (drawerTab === "audit") void loadAudit(); }, [drawerTab, user?.id]);
  useEffect(() => {
    if (drawerTab === "evidence" && activeEvidenceId) {
      requestAnimationFrame(() => document.getElementById(`inspector-${activeEvidenceId}`)?.scrollIntoView({ behavior: "smooth", block: "center" }));
    }
  }, [drawerTab, activeEvidenceId, selected?.id]);

  return (
    <aside className="flex min-h-0 w-[390px] shrink-0 flex-col border-l border-slate-200 bg-slate-50">
      <div className="flex h-13 items-center justify-between border-b border-slate-200 bg-white px-4 py-2">
        <div><h2 className="text-sm font-semibold text-slate-800">Inspector</h2><p className="text-xs text-slate-400">证据、观测与策略审计</p></div>
        <Button variant="ghost" size="icon" aria-label="关闭检查器" onClick={() => setDrawer(false)}><X className="size-4" /></Button>
      </div>
      <div className="grid grid-cols-3 border-b border-slate-200 bg-white px-2 pt-1">
        {tabs.map((tab) => <button key={tab.id} type="button" onClick={() => setDrawer(true, tab.id)} className={cn("border-b-2 px-2 py-2.5 text-xs font-medium transition", drawerTab === tab.id ? "border-teal-600 text-teal-700" : "border-transparent text-slate-500 hover:text-slate-800")}>{tab.label}</button>)}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {drawerTab === "evidence" && <div className="space-y-3">
          <div className="mb-4 flex items-center justify-between"><p className="text-xs text-slate-500">{selected ? `消息 #${selected.id}` : "尚未选择回答"}</p><Badge>{evidence.length} 条证据</Badge></div>
          {evidence.length ? evidence.map(([id, item]) => <EvidenceCard key={id} id={id} evidence={item} active={activeEvidenceId === id} />) : <div className="rounded-xl border border-dashed border-slate-300 px-5 py-10 text-center text-sm text-slate-400"><Database className="mx-auto mb-2 size-6" />选择一条已完成的回答查看证据</div>}
        </div>}

        {drawerTab === "trace" && <div className="space-y-4">
          <div className="grid grid-cols-2 gap-2">
            {[["Prompt", metadata?.usage?.prompt_tokens], ["Completion", metadata?.usage?.completion_tokens], ["Cached", metadata?.usage?.cached_tokens], ["Latency", metadata?.usage?.latency_ms !== undefined ? `${metadata.usage.latency_ms} ms` : undefined]].map(([label, value]) => <div key={String(label)} className="rounded-lg border border-slate-200 bg-white p-3"><p className="text-xs text-slate-400">{label}</p><p className="mt-1 font-mono text-sm font-semibold text-slate-700">{String(value ?? "-")}</p></div>)}
          </div>
          <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
            <table className="w-full text-left text-xs"><thead className="bg-slate-100 text-slate-500"><tr><th className="px-3 py-2 font-medium">节点</th><th className="px-3 py-2 font-medium">耗时</th><th className="px-3 py-2 font-medium">摘要</th></tr></thead><tbody className="divide-y divide-slate-100">
              {(metadata?.trace ?? []).map((node, index) => <tr key={`${node.node}-${index}`}><td className="px-3 py-2.5 font-medium text-slate-700">{node.node}</td><td className="px-3 py-2.5 font-mono text-slate-500">{node.duration_ms ?? "-"} ms</td><td className="max-w-[145px] truncate px-3 py-2.5 text-slate-500" title={JSON.stringify(node)}>{node.decision ?? node.route ?? (node.error ? "error" : "done")}</td></tr>)}
              {!metadata?.trace?.length && <tr><td colSpan={3} className="px-3 py-8 text-center text-slate-400">暂无 Trace 数据</td></tr>}
            </tbody></table>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4"><h3 className="mb-2 text-sm font-semibold text-slate-700">Guard Flags</h3>{metadata?.guard_flags?.length ? <pre className="overflow-auto text-xs text-amber-700">{JSON.stringify(metadata.guard_flags, null, 2)}</pre> : <p className="text-sm text-emerald-700">未触发合规红线</p>}</div>
        </div>}

        {drawerTab === "audit" && (user?.role === "advisor" ? <div className="rounded-xl border border-amber-200 bg-amber-50 p-5"><ShieldAlert className="mb-3 size-6 text-amber-700" /><h3 className="font-semibold text-amber-900">审计日志访问受限</h3><p className="mt-2 text-sm leading-6 text-amber-800">审计日志仅对合规员 / 管理员开放，可在顶栏一键切换 compliance1 查看。</p></div> : <div className="space-y-3">
          <div className="flex items-center justify-between"><span className="text-xs text-slate-500">共 {auditLogs.length} 条记录</span><Button variant="outline" size="sm" onClick={() => void loadAudit()} disabled={auditLoading}><RefreshCw className={cn("size-3.5", auditLoading && "animate-spin")} />刷新</Button></div>
          {auditError && <p className="rounded-lg bg-rose-50 p-3 text-sm text-rose-700">{auditError}</p>}
          {auditLogs.map((log) => <article key={log.id} className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="flex items-start justify-between gap-2"><div className="flex min-w-0 items-center gap-2"><FileText className="size-4 shrink-0 text-slate-400" /><span className="truncate text-sm font-semibold text-slate-700">{log.action}</span></div><Badge variant={decisionVariant(log.policy_decision)}>{log.policy_decision ?? "N/A"}</Badge></div>
            <p className="mt-2 break-all text-xs text-slate-500">{log.resource}</p><div className="mt-2 flex justify-between text-xs text-slate-400"><span>actor #{log.actor_user_id ?? "system"}</span><span>{new Date(log.created_at).toLocaleString("zh-CN")}</span></div>
            <details className="mt-2 text-xs"><summary className="cursor-pointer text-slate-500">策略详情</summary><pre className="mt-2 overflow-auto rounded bg-slate-50 p-2 text-slate-600">{JSON.stringify(log.details, null, 2)}</pre></details>
          </article>)}
          {!auditLoading && !auditLogs.length && !auditError && <p className="py-10 text-center text-sm text-slate-400">暂无审计记录</p>}
        </div>)}
      </div>
    </aside>
  );
}
