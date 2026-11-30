import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, RefreshCw, Search } from "lucide-react";
import { apiFetch } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { formatAuditLog } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import type { AuditLogItem } from "@/types/api";

const decisions = ["全部", "需审批拦截", "已放行", "已批准", "已驳回", "已拒绝"] as const;

export function AuditLogPage({ isDeveloperMode }: { isDeveloperMode: boolean }) {
  const [logs, setLogs] = useState<AuditLogItem[]>([]); const [loading, setLoading] = useState(true); const [error, setError] = useState<string | null>(null);
  const [decision, setDecision] = useState<(typeof decisions)[number]>("全部"); const [query, setQuery] = useState(""); const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const load = useCallback(async () => { setLoading(true); setError(null); try { setLogs(await apiFetch<AuditLogItem[]>("/api/audit-logs")); } catch (reason) { setError(reason instanceof Error ? reason.message : "审计日志加载失败"); } finally { setLoading(false); } }, []);
  useEffect(() => { void load(); }, [load]);
  const rows = useMemo(() => logs.map((log) => ({ log, formatted: formatAuditLog(log) })).filter(({ log, formatted }) => (decision === "全部" || formatted.decisionLabel === decision) && (!query.trim() || `${log.actor_username ?? ""} ${log.resource} ${formatted.targetLabel}`.toLowerCase().includes(query.trim().toLowerCase()))), [logs, decision, query]);
  return <section className="min-h-0 flex-1 overflow-y-auto bg-slate-50 p-5 sm:p-8"><div className="mx-auto max-w-7xl">
    <div className="mb-6 flex flex-wrap items-start justify-between gap-4"><div><h2 className="text-xl font-semibold text-slate-900">业务审计日志</h2><p className="mt-1 text-sm text-slate-500">用业务语言查看权限核查、审批与智能体操作记录。</p></div><Button variant="outline" onClick={() => void load()} disabled={loading}><RefreshCw className={cn("size-4", loading && "animate-spin")} />刷新</Button></div>
    <div className="mb-4 flex flex-wrap gap-2"><label className="relative min-w-[260px] flex-1"><Search className="absolute left-3 top-3 size-4 text-slate-400" /><Input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="按客户编号或用户名搜索" className="pl-9" /></label><div className="relative"><select value={decision} onChange={(event) => setDecision(event.target.value as typeof decision)} className="h-10 appearance-none rounded-lg border border-slate-200 bg-white pl-3 pr-9 text-sm outline-none"><>{decisions.map((item) => <option key={item}>{item}</option>)}</></select><ChevronDown className="pointer-events-none absolute right-3 top-3 size-4 text-slate-400" /></div></div>
    {error && <p className="mb-4 rounded-xl bg-rose-50 p-3 text-sm text-rose-700">{error}</p>}
    <div className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm"><div className="overflow-x-auto"><table className="w-full min-w-[900px] text-left text-sm"><thead className="bg-slate-100 text-slate-500"><tr>{["时间", "操作人", "行为", "对象", "结果", "说明"].map((item) => <th key={item} className="px-4 py-3 font-medium">{item}</th>)}</tr></thead><tbody className="divide-y divide-slate-100">{rows.map(({ log, formatted }) => <Fragment key={log.id}><tr className="align-top hover:bg-slate-50"><td className="whitespace-nowrap px-4 py-3 text-xs text-slate-500">{new Date(log.created_at).toLocaleString("zh-CN")}</td><td className="px-4 py-3 font-medium text-slate-700">{formatted.actorLabel}</td><td className="px-4 py-3 text-slate-700">{formatted.actionLabel}</td><td className="px-4 py-3 text-slate-600">{formatted.targetLabel}</td><td className="px-4 py-3"><Badge variant={formatted.decisionVariant}>{formatted.decisionLabel}</Badge></td><td className="px-4 py-3 text-slate-600">{formatted.reasonLabel}{isDeveloperMode && <button type="button" onClick={() => setExpanded((current) => { const next = new Set(current); if (next.has(log.id)) next.delete(log.id); else next.add(log.id); return next; })} className="ml-2 text-xs font-medium text-indigo-700">{expanded.has(log.id) ? "收起技术字段" : "展开技术字段"}</button>}</td></tr>{isDeveloperMode && expanded.has(log.id) && <tr><td colSpan={6} className="bg-slate-950 p-4"><pre className="overflow-auto text-xs text-slate-200">{JSON.stringify({ action: log.action, resource: log.resource, policy_decision: log.policy_decision, details: log.details }, null, 2)}</pre></td></tr>}</Fragment>)}</tbody></table></div>{!loading && !rows.length && <p className="py-14 text-center text-sm text-slate-400">没有符合条件的审计记录</p>}</div>
  </div></section>;
}
