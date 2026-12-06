import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Clock3, LoaderCircle, RefreshCw, ShieldCheck, XCircle } from "lucide-react";
import { decideApproval, getApproval, subscribeApprovalEvents } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatApprovalSummary, formatApprovalType, formatToolName } from "@/lib/formatters";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatStore } from "@/stores/useChatStore";
import type { ApprovalExecutionStatus, ApprovalStatus, PendingApprovalPayload } from "@/types/api";

const statusMeta: Record<ApprovalStatus, { label: string; variant: "warning" | "success" | "danger"; icon: typeof Clock3 }> = {
  pending: { label: "待审批", variant: "warning", icon: Clock3 },
  approved: { label: "已批准", variant: "success", icon: CheckCircle2 },
  rejected: { label: "已驳回", variant: "danger", icon: XCircle },
};

const execLabels: Record<ApprovalExecutionStatus, string> = {
  idle: "等待合规审批",
  queued: "已批准 · 排队续跑中",
  running: "后台正在从断点续跑…",
  completed: "续跑完成 · 已写回结果",
  failed: "后台续跑异常 · 待合规补偿重试",
};

export function ApprovalInlineCard({ approval, onNavigate, onApprovalChanged, children }: {
  approval: PendingApprovalPayload & { status: ApprovalStatus };
  onNavigate: (view: "approvals") => void;
  onApprovalChanged?: () => void | Promise<void>;
  children?: React.ReactNode;
}) {
  const user = useAuthStore((state) => state.user);
  const refreshActiveSession = useChatStore((state) => state.refreshActiveSession);
  const [status, setStatus] = useState<ApprovalStatus>(approval.status);
  const [execStatus, setExecStatus] = useState<ApprovalExecutionStatus>(approval.execution_status ?? (approval.status === "pending" ? "idle" : "completed"));
  const [execError, setExecError] = useState<string | null>(approval.execution_error ?? null);
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setStatus(approval.status);
    setExecStatus(approval.execution_status ?? (approval.status === "pending" ? "idle" : "completed"));
    setExecError(approval.execution_error ?? null);
  }, [approval.status, approval.execution_status, approval.execution_error]);

  // Automatically subscribe to real-time SSE status updates while approval or async resume is in flight.
  useEffect(() => {
    if (execStatus === "completed" || execStatus === "failed") return;
    const controller = new AbortController();
    void subscribeApprovalEvents(
      approval.approval_id,
      (evt) => {
        setStatus(evt.status);
        setExecStatus(evt.execution_status);
        setExecError(evt.execution_error ?? null);
        if (evt.execution_status === "completed") {
          void refreshActiveSession();
          void onApprovalChanged?.();
        }
      },
      controller.signal,
    );
    return () => controller.abort();
  }, [approval.approval_id, execStatus, refreshActiveSession, onApprovalChanged]);

  const StatusIcon = statusMeta[status].icon;

  async function refresh() {
    setBusy(true); setError(null);
    try {
      const latest = await getApproval(approval.approval_id);
      setStatus(latest.status);
      setExecStatus(latest.execution_status);
      setExecError(latest.execution_error);
      await refreshActiveSession();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "刷新失败"); }
    finally { setBusy(false); }
  }

  async function decide(decision: "approved" | "rejected") {
    setBusy(true); setError(null);
    try {
      const response = await decideApproval(approval.approval_id, { decision, decision_note: remark || null });
      setStatus(response.approval.status);
      setExecStatus(response.execution_status);
      await onApprovalChanged?.();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "审批提交失败"); }
    finally { setBusy(false); }
  }

  return (
    <section className="mt-3 overflow-hidden rounded-2xl border border-amber-200 bg-gradient-to-br from-amber-50 to-indigo-50 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-amber-200/70 px-5 py-4">
        <div><p className="text-xs font-medium text-amber-700">审批单号 #{approval.approval_id}</p><h3 className="mt-1 text-base font-semibold text-slate-900">{formatApprovalType(approval.approval_type)}</h3></div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={statusMeta[status].variant}><StatusIcon className="mr-1 size-3" />{statusMeta[status].label}</Badge>
          {status !== "pending" && (
            <Badge variant={execStatus === "failed" ? "danger" : execStatus === "completed" ? "success" : "info"}>
              {(execStatus === "queued" || execStatus === "running") && <LoaderCircle className="mr-1 size-3 animate-spin" />}
              {execStatus === "failed" && <AlertTriangle className="mr-1 size-3" />}
              {execLabels[execStatus]}
            </Badge>
          )}
        </div>
      </div>
      <div className="space-y-4 px-5 py-4">
        <p className="text-sm leading-6 text-slate-700">{formatApprovalSummary(approval.approval_type, approval.summary, approval.client_id)}</p>
        {status === "pending" && children}
        <div className="flex flex-wrap gap-2">
          {approval.client_id && <Badge>客户 {approval.client_id}</Badge>}
          {approval.tasks.map((task) => <Badge key={task.task_id} variant="info">{formatToolName(task.tool_name)}</Badge>)}
        </div>
        {error && <p className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
        {execStatus === "failed" && execError && (
          <p className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">续跑失败：{execError}（已通知合规中心进行补偿重试）</p>
        )}
        {user?.role === "advisor" && (
          <div className="space-y-2">
            <p className="text-xs text-amber-800">
              {execStatus === "completed"
                ? "审批及后台续跑已完成，最新业务报告已自动写回下方对话。"
                : execStatus === "queued" || execStatus === "running"
                  ? "合规已处理完成，后台正在从检查点续跑业务任务，完成后将自动刷新本对话…"
                  : "该受控操作已推送至合规审批中心，系统正在实时监听审批状态，通过后将自动续跑并写回结果。"}
            </p>
            <div className="flex flex-wrap gap-2">
              <Button variant="outline" disabled={busy} onClick={() => onNavigate("approvals")}><ShieldCheck className="size-4" />查看我的审批</Button>
              <Button variant="outline" disabled={busy} onClick={() => void refresh()}><RefreshCw className={`size-4 ${busy ? "animate-spin" : ""}`} />刷新审批状态</Button>
            </div>
          </div>
        )}
        {(user?.role === "compliance" || user?.role === "admin") && status === "pending" && (
          <div className="space-y-2">
            <input value={remark} onChange={(event) => setRemark(event.target.value)} placeholder="审批意见，可选" className="h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-base outline-none focus:border-indigo-500" />
            <div className="flex gap-2">
              <Button disabled={busy} className="bg-emerald-700 hover:bg-emerald-800" onClick={() => void decide("approved")}>批准并异步续跑</Button>
              <Button disabled={busy} variant="danger" onClick={() => void decide("rejected")}>驳回</Button>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
