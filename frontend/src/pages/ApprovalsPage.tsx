import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Clock3, LoaderCircle, RefreshCw, RotateCcw, ShieldCheck, XCircle } from "lucide-react";
import { decideApproval, listApprovals, retryApproval, subscribeApprovalEvents } from "@/api/client";
import { EvidenceCard } from "@/components/InspectorDrawer";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatApprovalSummary, formatApprovalType, formatRole, formatToolName } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { useAuthStore } from "@/stores/useAuthStore";
import type { ApprovalExecutionStatus, ApprovalItem, ApprovalStatus, ApprovalStatusEvent, ApprovalTask } from "@/types/api";

type Filter = ApprovalStatus | "all";
const filters: Array<{ id: Filter; label: string }> = [{ id: "pending", label: "待审批" }, { id: "approved", label: "已通过" }, { id: "rejected", label: "已驳回" }, { id: "all", label: "全部" }];
const statusMeta = {
  pending: { label: "待审批", variant: "warning" as const, icon: Clock3 },
  approved: { label: "已批准", variant: "success" as const, icon: CheckCircle2 },
  rejected: { label: "已驳回", variant: "danger" as const, icon: XCircle },
};
const executionMeta: Record<ApprovalExecutionStatus, { label: string; variant: "default" | "info" | "success" | "danger" | "warning" }> = {
  idle: { label: "等待审批", variant: "default" },
  queued: { label: "已入队 · 待续跑", variant: "info" },
  running: { label: "后台续跑中…", variant: "warning" },
  completed: { label: "续跑完成", variant: "success" },
  failed: { label: "续跑失败 · 待补偿", variant: "danger" },
};
const argumentLabels: Record<string, string> = { client_id: "客户", alert_type: "预警类型", severity: "风险等级", title: "标题", detail: "说明", query: "检索问题", ts_code: "证券代码", start_date: "开始日期", end_date: "结束日期" };
const valueLabels: Record<string, string> = { margin_warning: "两融维保预警", suitability_mismatch: "适当性错配", concentration_risk: "集中度风险", high: "高危", critical: "严重", medium: "中等", low: "低" };
const riskFields = ["alert_type", "severity", "title", "detail"] as const;
type RiskField = (typeof riskFields)[number];
const riskOptions = {
  alert_type: ["margin_warning", "suitability_mismatch", "concentration_risk"],
  severity: ["low", "medium", "high", "critical"],
};

function readableArguments(task: ApprovalTask) {
  return Object.entries(task.arguments).map(([key, value]) => `${argumentLabels[key] ?? "业务参数"}：${value === null ? "待补全" : valueLabels[String(value)] ?? String(value)}`);
}

export function ApprovalsPage({ onPendingCount }: { onPendingCount: (count: number) => void }) {
  const user = useAuthStore((state) => state.user);
  const [filter, setFilter] = useState<Filter>("pending");
  const [items, setItems] = useState<ApprovalItem[]>([]);
  const [pendingCount, setPendingCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [notes, setNotes] = useState<Record<number, string>>({});
  const [riskEdits, setRiskEdits] = useState<Record<number, Record<string, Partial<Record<RiskField, string>>>>>({});
  const [error, setError] = useState<string | null>(null);
  const [liveNotice, setLiveNotice] = useState<ApprovalStatusEvent | null>(null);
  const controllersRef = useRef<Map<number, AbortController>>(new Map());
  const canReview = user?.role === "compliance" || user?.role === "admin";

  function riskValue(approvalId: number, task: ApprovalTask, field: RiskField) {
    return riskEdits[approvalId]?.[task.task_id]?.[field] ?? String(task.arguments[field] ?? (field === "severity" ? "high" : ""));
  }

  function editRiskField(approvalId: number, taskId: string, field: RiskField, value: string) {
    setRiskEdits((current) => ({
      ...current,
      [approvalId]: {
        ...current[approvalId],
        [taskId]: { ...current[approvalId]?.[taskId], [field]: value },
      },
    }));
  }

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

  const watchApproval = useCallback((approvalId: number) => {
    controllersRef.current.get(approvalId)?.abort();
    const controller = new AbortController();
    controllersRef.current.set(approvalId, controller);
    void subscribeApprovalEvents(
      approvalId,
      (evt) => {
        setLiveNotice(evt);
        setItems((prev) =>
          prev.map((row) =>
            row.id === evt.approval_id
              ? {
                  ...row,
                  status: evt.status,
                  execution_status: evt.execution_status,
                  execution_error: evt.execution_error ?? null,
                  retry_count: evt.retry_count ?? row.retry_count,
                  version: evt.version ?? row.version,
                  result_message_id: evt.result_message_id ?? row.result_message_id,
                }
              : row,
          ),
        );
        if (evt.execution_status === "completed" || evt.execution_status === "failed") {
          controllersRef.current.delete(approvalId);
          void load();
        }
      },
      controller.signal,
    );
  }, [load]);

  useEffect(() => {
    for (const item of items) {
      if ((item.execution_status === "queued" || item.execution_status === "running") && !controllersRef.current.has(item.id)) {
        watchApproval(item.id);
      }
    }
  }, [items, watchApproval]);

  useEffect(() => {
    const map = controllersRef.current;
    return () => {
      for (const controller of map.values()) controller.abort();
      map.clear();
    };
  }, []);

  async function decide(item: ApprovalItem, decision: "approved" | "rejected") {
    setBusyId(item.id); setError(null);
    try {
      const riskTasks = (item.arguments_json.tasks ?? []).filter((task) => task.tool_name === "create_risk_alert_ticket");
      const result = await decideApproval(item.id, {
        decision,
        decision_note: notes[item.id] || null,
        ...(decision === "approved" && riskTasks.length > 0 ? {
          edited_arguments: Object.fromEntries(riskTasks.map((task) => [
            task.task_id, Object.fromEntries(riskFields.map((field) => [field, riskValue(item.id, task, field).trim()])),
          ])),
        } : {}),
      });
      setLiveNotice({
        event: "queued",
        approval_id: item.id,
        status: result.approval.status,
        execution_status: result.execution_status,
        session_id: result.session_id,
      });
      watchApproval(item.id);
      await load();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "审批提交失败"); }
    finally { setBusyId(null); }
  }

  async function retry(item: ApprovalItem) {
    setBusyId(item.id); setError(null);
    try {
      const result = await retryApproval(item.id);
      setLiveNotice({
        event: "queued",
        approval_id: item.id,
        status: result.approval.status,
        execution_status: result.execution_status,
        retry_count: result.approval.retry_count,
        session_id: result.session_id,
      });
      watchApproval(item.id);
      await load();
    } catch (reason) { setError(reason instanceof Error ? reason.message : "失败补偿重试提交失败"); }
    finally { setBusyId(null); }
  }

  return (
    <section className="min-h-0 flex-1 overflow-y-auto bg-slate-50 p-5 sm:p-8">
      <div className="mx-auto max-w-6xl">
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-xl font-semibold text-slate-900">{user?.role === "advisor" ? "我的审批" : "合规审批中心"}</h2>
              <Badge variant={pendingCount ? "danger" : "success"}>{pendingCount} 笔待审批</Badge>
            </div>
            <p className="mt-1 text-sm text-slate-500">审批采用分布式锁 + 乐观锁防重并异步解耦续跑：提交即秒回，后台完成自动写回投顾会话。</p>
          </div>
          <Button variant="outline" onClick={() => void load()} disabled={loading}><RefreshCw className={cn("size-4", loading && "animate-spin")} />刷新</Button>
        </div>
        <div className="mb-5 flex flex-wrap gap-2">{filters.map((item) => <button key={item.id} type="button" onClick={() => setFilter(item.id)} className={cn("rounded-full border px-4 py-2 text-sm font-medium", filter === item.id ? "border-teal-700 bg-teal-700 text-white" : "border-slate-200 bg-white text-slate-600 hover:border-teal-300")}>{item.label}</button>)}</div>
        {error && <p className="mb-4 rounded-xl border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700">{error}</p>}
        {liveNotice && (
          <div className={cn("mb-5 rounded-2xl border p-5", liveNotice.execution_status === "failed" ? "border-rose-200 bg-rose-50" : "border-indigo-200 bg-indigo-50")}>
            <div className="flex flex-wrap items-center gap-2">
              {liveNotice.execution_status === "completed" ? (
                <ShieldCheck className="size-5 text-emerald-700" />
              ) : liveNotice.execution_status === "failed" ? (
                <AlertTriangle className="size-5 text-rose-700" />
              ) : (
                <LoaderCircle className="size-5 animate-spin text-indigo-700" />
              )}
              <h3 className="font-semibold text-slate-900">审批单 #{liveNotice.approval_id} 异步续跑状态</h3>
              <Badge variant={executionMeta[liveNotice.execution_status]?.variant ?? "info"}>{executionMeta[liveNotice.execution_status]?.label ?? liveNotice.execution_status}</Badge>
              {typeof liveNotice.evidence_count === "number" && <Badge variant="success">{liveNotice.evidence_count} 条证据</Badge>}
            </div>
            {liveNotice.execution_status === "completed" && (
              <>
                <p className="mt-3 line-clamp-4 whitespace-pre-wrap text-sm leading-6 text-indigo-900">{liveNotice.answer_preview || "审批决定已生效，后台断点续跑完成并已写回申请人会话。"}</p>
                {liveNotice.session_id && <p className="mt-2 text-xs text-indigo-700">最终报告已自动推送到原申请人会话（会话 #{liveNotice.session_id}）。</p>}
              </>
            )}
            {(liveNotice.execution_status === "queued" || liveNotice.execution_status === "running") && (
              <p className="mt-2 text-sm text-indigo-800">审批结论已安全落库，后台 Worker 正在从 PostgreSQL 检查点续跑原任务，您可继续处理其他待审单据…</p>
            )}
            {liveNotice.execution_status === "failed" && (
              <p className="mt-2 text-sm text-rose-700">续跑异常：{liveNotice.execution_error ?? "未知错误"}。审批结论保持不变，可在下方「已通过/已驳回」中点击「失败补偿重试」。</p>
            )}
          </div>
        )}
        <div className="space-y-4">{items.map((item) => {
          const meta = statusMeta[item.status];
          const StatusIcon = meta.icon;
          const exec = executionMeta[item.execution_status] ?? executionMeta.idle;
          const tasks = item.arguments_json.tasks ?? [];
          const riskTasks = tasks.filter((task) => task.tool_name === "create_risk_alert_ticket");
          const incompleteRiskTicket = riskTasks.some((task) => riskFields.some((field) => !riskValue(item.id, task, field).trim()));
          const evidence = Object.entries(item.arguments_json.evidence ?? {});
          return (
            <article key={item.id} className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <p className="text-xs font-medium text-slate-400">审批单 #{item.id} · v{item.version} · {new Date(item.created_at).toLocaleString("zh-CN")}</p>
                  <h3 className="mt-1 text-base font-semibold text-slate-900">{formatApprovalType(item.approval_type)}</h3>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={meta.variant}><StatusIcon className="mr-1 size-3" />{meta.label}</Badge>
                  {item.status !== "pending" && <Badge variant={exec.variant}>{(item.execution_status === "queued" || item.execution_status === "running") && <LoaderCircle className="mr-1 size-3 animate-spin" />}{exec.label}</Badge>}
                  {item.retry_count > 0 && <Badge>已重试 {item.retry_count} 次</Badge>}
                </div>
              </div>
              <p className="mt-3 text-sm leading-6 text-slate-700">{formatApprovalSummary(item.approval_type, item.summary, item.client_id, item.requester_username)}</p>
              <div className="mt-3 flex flex-wrap gap-2">
                <Badge>申请人：{item.requester_username ?? `用户 #${item.requester_id}`}</Badge>
                {item.requester_role && <Badge>{formatRole(item.requester_role)}</Badge>}
                {item.client_id && <Badge variant="info">客户 {item.client_id}</Badge>}
              </div>
              {tasks.length > 0 && (
                <div className="mt-4 space-y-2">
                  {tasks.map((task) => (
                    <div key={task.task_id} className="rounded-xl bg-slate-50 p-3">
                      <p className="text-sm font-medium text-slate-700">{formatToolName(task.tool_name)}</p>
                      <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1">
                        {readableArguments(task).map((value) => <span key={value} className="text-xs text-slate-500">{value}</span>)}
                      </div>
                      {canReview && item.status === "pending" && task.tool_name === "create_risk_alert_ticket" && (
                        <div className="mt-3 grid gap-3 sm:grid-cols-2">
                          {riskFields.map((field) => {
                            const value = riskValue(item.id, task, field);
                            const onChange = (event: { target: { value: string } }) => editRiskField(item.id, task.task_id, field, event.target.value);
                            const inputClass = "mt-1 w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm";
                            return (
                              <label key={field} className={cn("text-xs font-medium text-slate-700", field === "detail" && "sm:col-span-2")}>
                                {argumentLabels[field]}
                                {field === "alert_type" || field === "severity" ? (
                                  <select value={value} onChange={onChange} className={inputClass} required>
                                    {field === "alert_type" && <option value="">请选择预警类型</option>}
                                    {riskOptions[field].map((option) => <option key={option} value={option}>{valueLabels[option]}</option>)}
                                  </select>
                                ) : field === "detail" ? (
                                  <textarea value={value} onChange={onChange} className={inputClass} maxLength={4000} required />
                                ) : (
                                  <input value={value} onChange={onChange} className={inputClass} maxLength={200} required />
                                )}
                              </label>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
              {evidence.length > 0 && (
                <details className="mt-4">
                  <summary className="cursor-pointer text-sm font-medium text-slate-700">审批前核查证据（{evidence.length}）</summary>
                  <div className="mt-2 grid gap-2">
                    {evidence.map(([id, entry]) => <EvidenceCard key={id} id={id} evidence={entry} />)}
                  </div>
                </details>
              )}
              {item.status !== "pending" && (
                <div className="mt-4 rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-600">
                  审批人：{item.approver_username ?? "—"}{item.decision_note ? ` · 意见：${item.decision_note}` : ""}
                </div>
              )}
              {item.execution_status === "failed" && (
                <div className="mt-4 rounded-xl border border-rose-200 bg-rose-50 p-3.5">
                  <p className="text-sm font-medium text-rose-800">后台续跑执行失败</p>
                  <p className="mt-1 break-all font-mono text-xs text-rose-700">{item.execution_error ?? "执行超时或服务异常"}</p>
                  {canReview && (
                    <div className="mt-3">
                      <Button size="sm" variant="danger" disabled={busyId !== null} onClick={() => void retry(item)}>
                        <RotateCcw className="size-3.5" />失败补偿重试
                      </Button>
                    </div>
                  )}
                </div>
              )}
              {canReview && item.status === "pending" && (
                <div className="mt-4 border-t border-slate-100 pt-4">
                  <input value={notes[item.id] ?? ""} onChange={(event) => setNotes((current) => ({ ...current, [item.id]: event.target.value }))} placeholder="审批意见，可选" className="h-10 w-full rounded-lg border border-slate-200 px-3 text-base outline-none focus:border-teal-600" />
                  <div className="mt-3 flex flex-wrap items-center gap-2">
                    <Button disabled={busyId !== null || incompleteRiskTicket} className="bg-emerald-700 hover:bg-emerald-800" onClick={() => void decide(item, "approved")}>批准并异步续跑</Button>
                    <Button disabled={busyId !== null} variant="danger" onClick={() => void decide(item, "rejected")}>驳回</Button>
                    {busyId === item.id && <span className="text-sm text-indigo-700">正在提交审批…</span>}
                  </div>
                </div>
              )}
            </article>
          );
        })}</div>
        {!loading && !items.length && <div className="rounded-2xl border border-dashed border-slate-300 bg-white py-16 text-center text-sm text-slate-400">当前筛选条件下暂无审批单</div>}
      </div>
    </section>
  );
}
