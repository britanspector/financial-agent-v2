import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, Clock3, RefreshCw, RotateCcw, ShieldCheck, XCircle } from "lucide-react";
import { decideApproval, listApprovals } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatApprovalSummary, formatApprovalType, formatRole, formatToolName } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { useAuthStore } from "@/stores/useAuthStore";
import type { ApprovalDecisionResponse, ApprovalItem, ApprovalStatus, ApprovalTask } from "@/types/api";

type Filter = ApprovalStatus | "all";
const filters: Array<{ id: Filter; label: string }> = [{ id: "pending", label: "待审批" }, { id: "approved", label: "已通过" }, { id: "rejected", label: "已驳回" }, { id: "all", label: "全部" }];
const statusMeta = { pending: { label: "待审批", variant: "warning" as const, icon: Clock3 }, approved: { label: "已批准", variant: "success" as const, icon: CheckCircle2 }, rejected: { label: "已驳回", variant: "danger" as const, icon: XCircle } };
const argumentLabels: Record<string, string> = { client_id: "客户", alert_type: "预警类型", severity: "风险等级", title: "标题", detail: "说明", query: "检索问题", ts_code: "证券代码", start_date: "开始日期", end_date: "结束日期" };
const valueLabels: Record<string, string> = { margin_warning: "两融维保预警", suitability_mismatch: "适当性错配", concentration_risk: "集中度风险", high: "高危", critical: "严重", medium: "中等" };

function readableArguments(task: ApprovalTask) {
  return Object.entries(task.arguments).map(([key, value]) => `${argumentLabels[key] ?? "业务参数"}：${valueLabels[String(value)] ?? String(value)}`);
}

export function ApprovalsPage({ onPendingCount, onSwitchToAdvisor }: { onPendingCount: (count: number) => void; onSwitchToAdvisor: (sessionId: number | null) => Promise<void> }) {
  const user = useAuthStore((state) => state.user);
  const [filter, setFilter] = useState<Filter>("pending");
  const [items, setItems] = useState<ApprovalItem[]>([]);
  const [pendingCount, setPendingCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [notes, setNotes] = useState<Record<number, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [preview, setPreview] = useState<ApprovalDecisionResponse | null>(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const [visible, pending] = await Promise.all([listApprovals(filter === "all" ? undefined : filter), filter === "pending" ? Promise.resolve(null) : listApprovals("pending")]);
      setItems(visible);
      const count = pending?.length ?? visible.length;
      setPendingCount(count); onPendingCount(count);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "审批列表加载失败"); }
    finally { setLoading(false); }
  }, [filter, onPendingCount]);

  useEffect(() => { void load(); }, [load]);

  async function decide(item: ApprovalItem, decision: "approved" | "rejected") {
    setBusyId(item.id); setError(null); setPreview(null);
    try {
      const result = await decideApproval(item.id, { decision, decision_note: notes[item.id] || null });
      setPreview(result);
      await load();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "审批提交失败"); }
    finally { setBusyId(null); }
  }

  return (
    <section className="min-h-0 flex-1 overflow-y-auto bg-slate-50 p-5 sm:p-8">
      <div className="mx-auto max-w-6xl">
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4"><div><div className="flex items-center gap-2"><h2 className="text-xl font-semibold text-slate-900">{user?.role === "advisor" ? "我的审批" : "合规审批中心"}</h2><Badge variant={pendingCount ? "danger" : "success"}>{pendingCount} 笔待审批</Badge></div><p className="mt-1 text-sm text-slate-500">审批后将从 PostgreSQL 检查点自动续跑原业务任务。</p></div><Button variant="outline" onClick={() => void load()} disabled={loading}><RefreshCw className={cn("size-4", loading && "animate-spin")} />刷新</Button></div>
        <div className="mb-5 flex flex-wrap gap-2">{filters.map((item) => <button key={item.id} type="button" onClick={() => setFilter(item.id)} className={cn("rounded-full border px-4 py-2 text-sm font-medium", filter === item.id ? "border-teal-700 bg-teal-700 text-white" : "border-slate-200 bg-white text-slate-600 hover:border-teal-300")}>{item.label}</button>)}</div>
        {error && <p className="mb-4 rounded-xl border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700">{error}</p>}
        {preview && <div className="mb-5 rounded-2xl border border-indigo-200 bg-indigo-50 p-5"><div className="flex items-center gap-2"><ShieldCheck className="size-5 text-indigo-700" /><h3 className="font-semibold text-indigo-950">续跑结果预览</h3><Badge variant="success">{Object.keys(preview.evidence).length} 条证据</Badge></div><p className="mt-3 line-clamp-4 whitespace-pre-wrap text-sm leading-6 text-indigo-900">{preview.answer || "审批决定已记录，原任务已完成续跑。"}</p><Button className="mt-4" onClick={() => void onSwitchToAdvisor(preview.session_id)}><RotateCcw className="size-4" />切回 advisor1 查看原会话</Button></div>}
        <div className="space-y-4">{items.map((item) => {
          const meta = statusMeta[item.status]; const StatusIcon = meta.icon; const tasks = item.arguments_json.tasks ?? [];
          return <article key={item.id} className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
            <div className="flex flex-wrap items-start justify-between gap-3"><div><p className="text-xs font-medium text-slate-400">审批单 #{item.id} · {new Date(item.created_at).toLocaleString("zh-CN")}</p><h3 className="mt-1 text-base font-semibold text-slate-900">{formatApprovalType(item.approval_type)}</h3></div><Badge variant={meta.variant}><StatusIcon className="mr-1 size-3" />{meta.label}</Badge></div>
            <p className="mt-3 text-sm leading-6 text-slate-700">{formatApprovalSummary(item.approval_type, item.summary, item.client_id, item.requester_username)}</p>
            <div className="mt-3 flex flex-wrap gap-2"><Badge>申请人：{item.requester_username ?? `用户 #${item.requester_id}`}</Badge>{item.requester_role && <Badge>{formatRole(item.requester_role)}</Badge>}{item.client_id && <Badge variant="info">客户 {item.client_id}</Badge>}</div>
            {tasks.length > 0 && <div className="mt-4 space-y-2">{tasks.map((task) => <div key={task.task_id} className="rounded-xl bg-slate-50 p-3"><p className="text-sm font-medium text-slate-700">{formatToolName(task.tool_name)}</p><div className="mt-1 flex flex-wrap gap-x-4 gap-y-1">{readableArguments(task).map((value) => <span key={value} className="text-xs text-slate-500">{value}</span>)}</div></div>)}</div>}
            {item.status !== "pending" && <div className="mt-4 rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-600">审批人：{item.approver_username ?? "—"}{item.decision_note ? ` · 意见：${item.decision_note}` : ""}</div>}
            {(user?.role === "compliance" || user?.role === "admin") && item.status === "pending" && <div className="mt-4 border-t border-slate-100 pt-4"><input value={notes[item.id] ?? ""} onChange={(event) => setNotes((current) => ({ ...current, [item.id]: event.target.value }))} placeholder="审批意见，可选" className="h-10 w-full rounded-lg border border-slate-200 px-3 text-base outline-none focus:border-teal-600" /><div className="mt-3 flex flex-wrap items-center gap-2"><Button disabled={busyId !== null} className="bg-emerald-700 hover:bg-emerald-800" onClick={() => void decide(item, "approved")}>批准并续跑</Button><Button disabled={busyId !== null} variant="danger" onClick={() => void decide(item, "rejected")}>驳回</Button>{busyId === item.id && <span className="text-sm text-indigo-700">正在从 PostgreSQL 断点恢复执行并生成报告…</span>}</div></div>}
          </article>;
        })}</div>
        {!loading && !items.length && <div className="rounded-2xl border border-dashed border-slate-300 bg-white py-16 text-center text-sm text-slate-400">当前筛选条件下暂无审批单</div>}
      </div>
    </section>
  );
}
