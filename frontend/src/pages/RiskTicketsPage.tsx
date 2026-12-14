import { useCallback, useEffect, useState } from "react";
import { RefreshCw, ShieldAlert } from "lucide-react";
import { listRiskTickets } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { RiskAlertTicketItem } from "@/types/api";

const severities: Record<RiskAlertTicketItem["severity"], { label: string; variant: "danger" | "warning" | "info" | "default" }> = { low: { label: "低", variant: "default" }, high: { label: "高危", variant: "warning" }, critical: { label: "严重", variant: "danger" }, medium: { label: "中等", variant: "info" } };
const alertTypes: Record<string, string> = { margin_warning: "两融维保预警", suitability_mismatch: "适当性错配", concentration_risk: "集中度风险" };

export function RiskTicketsPage() {
  const [items, setItems] = useState<RiskAlertTicketItem[]>([]); const [loading, setLoading] = useState(true); const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => { setLoading(true); setError(null); try { setItems(await listRiskTickets()); } catch (reason) { setError(reason instanceof Error ? reason.message : "风险工单加载失败"); } finally { setLoading(false); } }, []);
  useEffect(() => { void load(); }, [load]);
  return <section className="min-h-0 flex-1 overflow-y-auto bg-slate-50 p-5 sm:p-8"><div className="mx-auto max-w-6xl"><div className="mb-6 flex items-start justify-between gap-4"><div><h2 className="text-xl font-semibold text-slate-900">风险预警工单</h2><p className="mt-1 text-sm text-slate-500">查看经合规审批后持久化的客户风险处置记录。</p></div><Button variant="outline" onClick={() => void load()} disabled={loading}><RefreshCw className={cn("size-4", loading && "animate-spin")} />刷新</Button></div>
    {error && <p className="mb-4 rounded-xl bg-rose-50 p-3 text-sm text-rose-700">{error}</p>}<div className="grid gap-4 lg:grid-cols-2">{items.map((item) => { const severity = severities[item.severity] ?? severities.medium; return <article key={item.id} className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm"><div className="flex items-start justify-between gap-3"><div className="flex min-w-0 gap-3"><span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-rose-50 text-rose-700"><ShieldAlert className="size-5" /></span><div className="min-w-0"><p className="text-xs font-medium text-slate-400">{item.ticket_no}</p><h3 className="mt-1 truncate font-semibold text-slate-900">{item.title}</h3></div></div><Badge variant={severity.variant}>{severity.label}</Badge></div><div className="mt-4 flex flex-wrap gap-2"><Badge variant="info">{alertTypes[item.alert_type] ?? "业务风险预警"}</Badge><Badge>客户 {item.client_id}</Badge><Badge>{item.status === "open" ? "待处置" : "处理中"}</Badge></div><p className="mt-4 text-sm leading-6 text-slate-600">{item.detail}</p><div className="mt-4 flex flex-wrap justify-between gap-2 border-t border-slate-100 pt-3 text-xs text-slate-400"><span>{item.approval_request_id ? `关联审批单 #${item.approval_request_id}` : "无关联审批单"}</span><span>{new Date(item.created_at).toLocaleString("zh-CN")}</span></div></article>; })}</div>{!loading && !items.length && <div className="rounded-2xl border border-dashed border-slate-300 bg-white py-16 text-center text-sm text-slate-400">暂无风险预警工单</div>}</div></section>;
}
