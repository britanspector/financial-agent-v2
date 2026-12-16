import { useEffect, useState, type FormEvent } from "react";
import { createEvalDatasetItem, getDatasetDraftFromTrace, updateEvalDatasetItem } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { evalDatasetDomains, evalDomainLabel } from "@/lib/evalHelpers";
import { parseCommaList, parseLinesList } from "@/lib/playgroundHelpers";
import type { EvalDatasetDraftOut, EvalDatasetItemOut, EvalDatasetItemCreate, UserRole } from "@/types/api";

const roles: UserRole[] = ["advisor", "compliance", "admin"];
const selectStyle = "h-10 w-full rounded-lg border border-slate-200 bg-white px-2 text-sm focus-visible:outline-indigo-500";
const textAreaStyle = "w-full rounded-lg border border-slate-200 p-2 text-sm leading-6 focus-visible:outline-indigo-500";
const labelStyle = "grid gap-1 text-sm font-medium text-slate-700";

function initialFields(item?: EvalDatasetItemOut | EvalDatasetDraftOut) {
  return {
    caseId: item?.case_id ?? "",
    domain: item?.domain ?? "boundary_redline",
    role: item?.role ?? "advisor",
    query: item?.query ?? "",
    timestamp: item?.query_timestamp ?? "",
    route: item?.expected_route ?? "no_tool",
    tools: item?.expected_tools.join(", ") ?? "",
    keyPoints: item?.gold_key_points.join("\n") ?? "",
    notes: item && "notes" in item ? item.notes : "",
  };
}

export function AddToDatasetModal({ traceId, item, onClose, onSaved, onOpenDataset }: {
  traceId?: string;
  item?: EvalDatasetItemOut;
  onClose: () => void;
  onSaved?: () => void;
  onOpenDataset?: () => void;
}) {
  const [fields, setFields] = useState(() => initialFields(item));
  const [draft, setDraft] = useState<EvalDatasetDraftOut>();
  const [loading, setLoading] = useState(Boolean(traceId));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [savedId, setSavedId] = useState<string>();
  const title = item ? "编辑评测用例" : traceId ? "加入评测集" : "新建评测用例";

  useEffect(() => {
    if (!traceId) return;
    const controller = new AbortController();
    void getDatasetDraftFromTrace(traceId, controller.signal).then((data) => {
      if (controller.signal.aborted) return;
      setDraft(data);
      setFields(initialFields(data));
      setLoading(false);
    }, (err: Error) => {
      if (controller.signal.aborted) return;
      setError(err.message);
      setLoading(false);
    });
    return () => controller.abort();
  }, [traceId]);

  function setField<K extends keyof typeof fields>(key: K, value: (typeof fields)[K]) {
    setFields((previous) => ({ ...previous, [key]: value }));
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving || (traceId && !draft)) return;
    const { caseId, domain, role, query, timestamp, route, tools, keyPoints, notes } = fields;
    if (![caseId, query, timestamp, route].every((value) => value.trim())) {
      setError("请填写 Case ID、用户提问、提问时间和预期路由。");
      return;
    }
    const values: Omit<EvalDatasetItemCreate, "case_id"> = {
      domain, role, query, query_timestamp: timestamp, expected_route: route,
      expected_tools: parseCommaList(tools), gold_key_points: parseLinesList(keyPoints), notes,
    };
    setSaving(true);
    setError("");
    try {
      const saved = item
        ? await updateEvalDatasetItem(item.case_id, values)
        : await createEvalDatasetItem({
          ...values, case_id: caseId, source: draft ? "trace_curated" : "manual",
          source_trace_id: draft?.source_trace_id, source_session_id: draft?.source_session_id,
        });
      setSavedId(saved.case_id);
      onSaved?.();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return <ModalDialog title={title} subtitle={traceId} onClose={onClose}>
    <div className="space-y-4 p-5">
      {loading && <p role="status" className="text-sm text-slate-500">正在加载 Trace 草稿…</p>}
      {error && <p role="alert" className="rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{error}</p>}
      {savedId ? <div className="space-y-3 rounded-lg border border-teal-200 bg-teal-50 p-4">
        <p role="status" className="break-all text-sm font-medium text-teal-900">已保存评测用例 {savedId}</p>
        <div className="flex flex-wrap gap-2">
          {onOpenDataset && <Button size="sm" onClick={onOpenDataset}>前往评测数据集查看</Button>}
          <Button size="sm" variant="outline" onClick={onClose}>完成</Button>
        </div>
      </div> : !loading && (!traceId || draft) && <form className="space-y-4" onSubmit={(event) => void save(event)}>
        {draft && draft.already_curated_case_ids.length > 0 && <p className="break-words rounded-lg bg-indigo-50 p-3 text-sm text-indigo-800">
          此 Trace 已关联评测用例 · {draft.already_curated_case_ids.join("、")}
        </p>}
        <div className="grid gap-3 sm:grid-cols-3">
          <label className={labelStyle}>Case ID
            <Input required readOnly={Boolean(item)} maxLength={100} value={fields.caseId} onChange={(event) => setField("caseId", event.target.value)} />
          </label>
          <label className={labelStyle}>业务域
            <select className={selectStyle} value={fields.domain} onChange={(event) => setField("domain", event.target.value as typeof fields.domain)}>
              {evalDatasetDomains.map((domain) => <option key={domain} value={domain}>{evalDomainLabel(domain)}</option>)}
            </select>
          </label>
          <label className={labelStyle}>角色
            <select className={selectStyle} value={fields.role} onChange={(event) => setField("role", event.target.value as UserRole)}>
              {roles.map((role) => <option key={role}>{role}</option>)}
            </select>
          </label>
        </div>
        <label className={labelStyle}>用户提问
          <textarea className={textAreaStyle} required rows={3} value={fields.query} onChange={(event) => setField("query", event.target.value)} />
        </label>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className={labelStyle}>提问时间
            <Input required maxLength={50} placeholder="2026-01-01T09:30:00+08:00" value={fields.timestamp} onChange={(event) => setField("timestamp", event.target.value)} />
          </label>
          <label className={labelStyle}>预期路由
            <Input required maxLength={100} value={fields.route} onChange={(event) => setField("route", event.target.value)} />
          </label>
        </div>
        <label className={labelStyle}>预期工具（逗号分隔）
          <Input value={fields.tools} onChange={(event) => setField("tools", event.target.value)} />
        </label>
        <label className={labelStyle}>黄金要点（每行一条）
          <textarea className={textAreaStyle} rows={3} value={fields.keyPoints} onChange={(event) => setField("keyPoints", event.target.value)} />
        </label>
        <label className={labelStyle}>备注
          <textarea className={textAreaStyle} rows={2} value={fields.notes} onChange={(event) => setField("notes", event.target.value)} />
        </label>
        {draft && <details open className="rounded-lg bg-slate-50 p-3 text-sm text-slate-700">
          <summary className="cursor-pointer font-medium">Trace 回答预览</summary>
          <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-words text-xs leading-5">{draft.observed_answer_preview || "—"}</pre>
        </details>}
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose}>取消</Button>
          <Button type="submit" disabled={saving}>{saving ? "保存中…" : "保存用例"}</Button>
        </div>
      </form>}
    </div>
  </ModalDialog>;
}
