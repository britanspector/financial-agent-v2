import { useState } from "react";
import { Download, Plus, RefreshCw } from "lucide-react";
import { deleteEvalDatasetItem, exportEvalDatasetJsonl, syncGoldenDataset, updateEvalDatasetItem } from "@/api/client";
import { AddToDatasetModal } from "@/components/AddToDatasetModal";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { evalDatasetDomains, evalDatasetSourceLabels, evalDomainLabel } from "@/lib/evalHelpers";
import type { EvalDatasetItemOut, EvalDatasetOut, EvalDatasetSource } from "@/types/api";

const sources = Object.keys(evalDatasetSourceLabels) as EvalDatasetSource[];
const selectStyle = "h-10 rounded-lg border border-slate-200 bg-white px-2 text-sm focus-visible:outline-indigo-500";

export function EvalDatasetManager({ dataset, refresh, onOpenTrace }: {
  dataset: EvalDatasetOut | null;
  refresh: () => Promise<void>;
  onOpenTrace?: (traceId: string) => void;
}) {
  const [domain, setDomain] = useState("");
  const [source, setSource] = useState("");
  const [search, setSearch] = useState("");
  const [showInactive, setShowInactive] = useState(false);
  const [editor, setEditor] = useState<EvalDatasetItemOut | "new" | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const term = search.trim().toLowerCase();
  const rows = (dataset?.cases ?? []).filter((item) =>
    (showInactive || item.is_active)
    && (!domain || item.domain === domain)
    && (!source || item.source === source)
    && [item.case_id, item.query].some((value) => value.toLowerCase().includes(term)),
  );

  async function perform(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function deleteItem(item: EvalDatasetItemOut) {
    if (!window.confirm(`确定删除评测用例 ${item.case_id}？`)) return;
    void perform(async () => {
      await deleteEvalDatasetItem(item.case_id);
      await refresh();
      setNotice(`已删除 ${item.case_id}`);
    });
  }

  async function download() {
    const blob = await exportEvalDatasetJsonl(showInactive);
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "eval_dataset.jsonl";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  return <div className="space-y-4">
    <div className="flex flex-wrap items-center justify-between gap-3">
      {dataset && <div className="flex flex-wrap gap-2">
        <Badge>总数 {dataset.total}</Badge>
        <Badge variant="success">启用数 {dataset.active_total}</Badge>
        {sources.map((value) => <Badge key={value} variant={value === "trace_curated" ? "info" : "default"}>
          {evalDatasetSourceLabels[value]} {dataset.by_source[value] ?? 0}
        </Badge>)}
      </div>}
      <div className="ml-auto flex flex-wrap gap-2">
        <Button disabled={busy} onClick={() => setEditor("new")} className="bg-indigo-700 hover:bg-indigo-800"><Plus className="size-4" />新建用例</Button>
        <Button variant="outline" disabled={busy} onClick={() => void perform(async () => {
          const result = await syncGoldenDataset();
          await refresh();
          setNotice(`已导入 ${result.imported} 条黄金用例，当前共 ${result.total} 条用例`);
        })}><RefreshCw className="size-4" />同步内置黄金集</Button>
        <Button variant="outline" disabled={busy} onClick={() => void perform(download)}><Download className="size-4" />导出 JSONL</Button>
      </div>
    </div>
    <div className="flex flex-wrap items-center gap-2">
      <select aria-label="数据集业务域" className={selectStyle} value={domain} onChange={(event) => setDomain(event.target.value)}>
        <option value="">全部业务域</option>
        {evalDatasetDomains.map((value) => <option key={value} value={value}>{evalDomainLabel(value)}</option>)}
      </select>
      <select aria-label="数据集来源" className={selectStyle} value={source} onChange={(event) => setSource(event.target.value)}>
        <option value="">全部来源</option>
        {sources.map((value) => <option key={value} value={value}>{evalDatasetSourceLabels[value]}</option>)}
      </select>
      <Input type="search" aria-label="搜索评测数据集" placeholder="搜索 Case ID / 提问" className="max-w-80"
        value={search} onChange={(event) => setSearch(event.target.value)} />
      <label className="flex items-center gap-2 px-2 text-sm text-slate-600">
        <input type="checkbox" checked={showInactive} onChange={(event) => setShowInactive(event.target.checked)} />显示停用用例
      </label>
    </div>
    {notice && <p role="status" className="rounded-lg bg-teal-50 p-3 text-sm text-teal-800">{notice}</p>}
    {error && <p role="alert" className="rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{error}</p>}
    <Card className="min-w-0 overflow-hidden">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[920px] text-left text-sm">
          <thead className="bg-slate-100 text-slate-600"><tr>
            {["Case ID / Trace", "业务域 / 来源", "角色", "提问", "预期路由 / 工具", "操作"].map((label) =>
              <th key={label} scope="col" className="px-4 py-3 font-medium">{label}</th>)}
          </tr></thead>
          <tbody className="divide-y divide-slate-100">
            {rows.map((item) => <tr key={item.case_id} className="align-top hover:bg-slate-50">
              <td className="max-w-56 space-y-1 break-all px-4 py-3 font-mono text-xs">
                <p className="font-semibold text-indigo-700">{item.case_id}</p>
                {item.source_trace_id && (onOpenTrace
                  ? <button className="text-left text-indigo-700 hover:underline" onClick={() => onOpenTrace(item.source_trace_id!)}>{item.source_trace_id}</button>
                  : <p className="text-slate-500">{item.source_trace_id}</p>)}
              </td>
              <td className="space-y-1 px-4 py-3">
                <div><Badge>{evalDomainLabel(item.domain)}</Badge></div>
                <div><Badge variant={item.source === "trace_curated" ? "info" : "default"}>{evalDatasetSourceLabels[item.source]}</Badge></div>
              </td>
              <td className="px-4 py-3 text-xs text-slate-600">{item.role}</td>
              <td className="max-w-80 px-4 py-3 leading-5 text-slate-700" title={item.query}>
                <p className="line-clamp-3 break-words">{item.query}</p>
              </td>
              <td className="max-w-56 space-y-1 break-all px-4 py-3 font-mono text-xs text-slate-600">
                <p>{item.expected_route}</p><p>{item.expected_tools.join(", ") || "—"}</p>
              </td>
              <td className="px-4 py-3">
                <div className="flex flex-wrap items-center gap-1.5">
                  <label className="mr-1 flex items-center gap-1 text-xs text-slate-700">
                    <input type="checkbox" role="switch" aria-label={`启用 ${item.case_id}`} checked={item.is_active} disabled={busy}
                      onChange={(event) => {
                        const is_active = event.target.checked;
                        void perform(async () => { await updateEvalDatasetItem(item.case_id, { is_active }); await refresh(); });
                      }} />启用
                  </label>
                  <Button size="sm" variant="outline" disabled={busy} onClick={() => setEditor(item)}>编辑</Button>
                  <Button size="sm" variant="danger" disabled={busy} onClick={() => deleteItem(item)}>删除</Button>
                </div>
              </td>
            </tr>)}
          </tbody>
        </table>
      </div>
      {rows.length === 0 && <p className="py-12 text-center text-sm text-slate-500">{dataset ? "没有符合当前筛选条件的用例" : "评测数据集尚未加载"}</p>}
    </Card>
    {editor && <AddToDatasetModal item={editor === "new" ? undefined : editor} onClose={() => setEditor(null)}
      onSaved={() => void perform(refresh)} />}
  </div>;
}
