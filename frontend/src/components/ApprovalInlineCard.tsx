import { useEffect, useState } from "react";
import { CheckCircle2, Clock3, RefreshCw, ShieldCheck, XCircle } from "lucide-react";
import { decideApproval, getApproval } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatApprovalSummary, formatApprovalType, formatToolName } from "@/lib/formatters";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatStore } from "@/stores/useChatStore";
import type { ApprovalStatus, PendingApprovalPayload } from "@/types/api";

const statusMeta: Record<ApprovalStatus, { label: string; variant: "warning" | "success" | "danger"; icon: typeof Clock3 }> = {
  pending: { label: "待审批", variant: "warning", icon: Clock3 },
  approved: { label: "已批准", variant: "success", icon: CheckCircle2 },
  rejected: { label: "已驳回", variant: "danger", icon: XCircle },
};

export function ApprovalInlineCard({ approval, onNavigate, onApprovalChanged }: {
  approval: PendingApprovalPayload & { status: ApprovalStatus };
  onNavigate: (view: "approvals") => void;
  onApprovalChanged?: () => void | Promise<void>;
}) {
  const user = useAuthStore((state) => state.user);
  const refreshActiveSession = useChatStore((state) => state.refreshActiveSession);
  const [status, setStatus] = useState<ApprovalStatus>(approval.status);
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => setStatus(approval.status), [approval.status]);
  const StatusIcon = statusMeta[status].icon;

  async function refresh() {
    setBusy(true); setError(null);
    try {
      const latest = await getApproval(approval.approval_id);
      setStatus(latest.status);
      await refreshActiveSession();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "刷新失败"); }
    finally { setBusy(false); }
  }

  async function decide(decision: "approved" | "rejected") {
    setBusy(true); setError(null);
    try {
      const response = await decideApproval(approval.approval_id, { decision, decision_note: remark || null });
      setStatus(response.approval.status);
      await refreshActiveSession();
      await onApprovalChanged?.();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "审批提交失败"); }
    finally { setBusy(false); }
  }

  return (
    <section className="mt-3 overflow-hidden rounded-2xl border border-amber-200 bg-gradient-to-br from-amber-50 to-indigo-50 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-amber-200/70 px-5 py-4">
        <div><p className="text-xs font-medium text-amber-700">审批单号 #{approval.approval_id}</p><h3 className="mt-1 text-base font-semibold text-slate-900">{formatApprovalType(approval.approval_type)}</h3></div>
        <Badge variant={statusMeta[status].variant}><StatusIcon className="mr-1 size-3" />{statusMeta[status].label}</Badge>
      </div>
      <div className="space-y-4 px-5 py-4">
        <p className="text-sm leading-6 text-slate-700">{formatApprovalSummary(approval.approval_type, approval.summary, approval.client_id)}</p>
        <div className="flex flex-wrap gap-2">
          {approval.client_id && <Badge>客户 {approval.client_id}</Badge>}
          {approval.tasks.map((task) => <Badge key={task.task_id} variant="info">{formatToolName(task.tool_name)}</Badge>)}
        </div>
        {error && <p className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
        {user?.role === "advisor" && <div className="space-y-2">
          <p className="text-xs text-amber-800">该受控操作已推送至合规审批中心，待合规审计员审批后系统将自动从断点续跑并写回结果。</p>
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" disabled={busy} onClick={() => onNavigate("approvals")}><ShieldCheck className="size-4" />查看我的审批</Button>
            <Button variant="outline" disabled={busy} onClick={() => void refresh()}><RefreshCw className={`size-4 ${busy ? "animate-spin" : ""}`} />刷新审批状态</Button>
          </div>
        </div>}
        {(user?.role === "compliance" || user?.role === "admin") && status === "pending" && <div className="space-y-2">
          <input value={remark} onChange={(event) => setRemark(event.target.value)} placeholder="审批意见，可选" className="h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-base outline-none focus:border-indigo-500" />
          <div className="flex gap-2"><Button disabled={busy} className="bg-emerald-700 hover:bg-emerald-800" onClick={() => void decide("approved")}>批准并续跑</Button><Button disabled={busy} variant="danger" onClick={() => void decide("rejected")}>驳回</Button></div>
          {busy && <p className="text-xs text-indigo-700">正在从 PostgreSQL 断点恢复执行并生成报告…</p>}
        </div>}
      </div>
    </section>
  );
}
