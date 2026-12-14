import { useState } from "react";
import { Activity, RefreshCw, Settings2 } from "lucide-react";
import { updatePolicy } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { CacheStats, PolicyCategory, PolicyConfigItem, PolicyValue, UserRole, WorkbenchBootstrapResponse } from "@/types/api";

type Timings = WorkbenchBootstrapResponse["stage_timings_ms"];

const groups: Record<PolicyCategory, string> = { risk: "风控阈值", cache: "缓存治理", eval: "评测门禁", observability: "观测治理" };
const stages: Record<keyof Timings, string> = {
  sessions_ms: "会话",
  approvals_ms: "审批",
  policies_ms: "策略",
  risk_summary_ms: "风险摘要",
  eval_summary_ms: "评测摘要",
  total_ms: "并行总耗时",
  sum_of_stages_ms: "阶段耗时总和",
};

function PolicyRow({ item, editable, onSave }: {
  item: PolicyConfigItem;
  editable: boolean;
  onSave: (key: string, value: PolicyValue) => Promise<void>;
}) {
  const [draft, setDraft] = useState(String(item.value));
  const [saving, setSaving] = useState(false);
  const kind = typeof item.value;
  const value = kind === "number" ? Number(draft) : kind === "boolean" ? draft === "true" : draft;
  const valid = kind !== "number" || (draft.trim() !== "" && Number.isFinite(value));

  return (
    <form
      className="grid gap-3 px-5 py-4 sm:grid-cols-[1fr_auto] sm:items-center"
      onSubmit={async (event) => {
        event.preventDefault();
        if (!editable || saving || !valid || value === item.value) return;
        setSaving(true);
        try { await onSave(item.key, value); } finally { setSaving(false); }
      }}
    >
      <div className="min-w-0 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          <label htmlFor={item.key} className="text-sm font-medium text-slate-900">{item.description}</label>
          <Badge variant="info">v{item.version}</Badge>
        </div>
        <p className="break-all font-mono text-xs text-slate-500">{item.key}</p>
        <p className="text-xs text-slate-600">当前值 {String(item.value)} · 更新人 {item.updated_by ?? "系统默认"}</p>
      </div>
      <div className="flex items-center gap-2">
        {kind === "boolean" ? (
          <select id={item.key} value={draft} disabled={!editable || saving} onChange={(event) => setDraft(event.target.value)}
            className="h-9 w-28 rounded-md border border-slate-200 bg-white px-2 text-sm">
            <option value="true">true</option><option value="false">false</option>
          </select>
        ) : (
          <Input id={item.key} type={kind === "number" ? "number" : "text"} step={kind === "number" ? "any" : undefined}
            value={draft} disabled={!editable || saving} onChange={(event) => setDraft(event.target.value)} className="w-28" />
        )}
        <Button type="submit" size="sm" disabled={!editable || saving || !valid || value === item.value}>
          {saving ? "保存中…" : "热更新生效"}
        </Button>
      </div>
    </form>
  );
}

export function PoliciesPage({ items, role, timings, cache, onRefresh, onUpdated }: {
  items: PolicyConfigItem[];
  role: UserRole;
  timings?: Timings;
  cache?: CacheStats;
  onRefresh: () => Promise<void>;
  onUpdated: (item: PolicyConfigItem) => void;
}) {
  const [notice, setNotice] = useState<{ text: string; error?: boolean } | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  async function save(key: string, value: PolicyValue) {
    try {
      const item = await updatePolicy(key, value);
      onUpdated(item);
      setNotice({ text: `策略已生效 · ${item.key} v${item.version}` });
    } catch (error) {
      setNotice({ text: error instanceof Error ? error.message : "策略更新失败", error: true });
    }
  }

  async function refresh() {
    setRefreshing(true);
    try {
      await onRefresh();
      setNotice({ text: "策略与性能指标已刷新" });
    } catch (error) {
      setNotice({ text: error instanceof Error ? error.message : "刷新失败", error: true });
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <section className="min-w-0 flex-1 overflow-auto bg-slate-50 px-4 py-6 sm:px-8">
      <div className="mx-auto max-w-5xl space-y-5">
        <header className="flex items-center justify-between gap-3">
          <h2 className="flex items-center gap-2 text-xl font-semibold text-slate-900">
            <Settings2 className="size-5 text-teal-700" /> 策略配置
          </h2>
          <Button variant="outline" size="sm" disabled={refreshing} onClick={() => void refresh()}>
            <RefreshCw className={refreshing ? "size-4 animate-spin" : "size-4"} /> 刷新
          </Button>
        </header>
        {notice && (
          <p role={notice.error ? "alert" : "status"} className={`rounded-lg px-4 py-2 text-sm ${notice.error ? "bg-rose-50 text-rose-800" : "bg-teal-50 text-teal-800"}`}>
            {notice.text}
          </p>
        )}
        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
          <h3 className="flex items-center gap-2 text-sm font-semibold text-slate-900">
            <Activity className="size-4 text-teal-700" /> 性能观测
          </h3>
          <dl className="mt-4 grid grid-cols-2 gap-4 tabular-nums sm:grid-cols-4">
            {timings && Object.entries(stages).map(([key, label]) => (
              <div key={key}>
                <dt className="text-xs text-slate-500">{label}</dt>
                <dd className="text-sm font-semibold text-slate-900">{timings[key as keyof Timings].toFixed(2)} ms</dd>
              </div>
            ))}
            {cache && (
              <>
                <div><dt className="text-xs text-slate-500">命中率</dt><dd className="text-sm font-semibold">{cache.hit_rate_pct}%</dd></div>
                <div><dt className="text-xs text-slate-500">Singleflight 合并次数</dt><dd className="text-sm font-semibold">{cache.singleflight_coalesced}</dd></div>
                <div><dt className="text-xs text-slate-500">防穿透空值命中</dt><dd className="text-sm font-semibold">{cache.null_hits}</dd></div>
              </>
            )}
          </dl>
          {!timings && !cache && <p className="text-sm text-slate-500">暂无性能数据</p>}
        </section>
        {Object.entries(groups).map(([category, label]) => {
          const matching = items.filter((item) => item.category === category);
          if (!matching.length) return null;
          return (
            <section key={category} className="divide-y divide-slate-100 rounded-xl border border-slate-200 bg-white shadow-sm">
              <h3 className="px-5 py-3 text-sm font-semibold text-slate-900">{label}</h3>
              {matching.map((item) => (
                <PolicyRow key={`${item.key}:${item.version}`} item={item} editable={role === "admin" || (role === "compliance" && category === "risk")} onSave={save} />
              ))}
            </section>
          );
        })}
        {!items.length && <p className="text-sm text-slate-500">暂无策略数据</p>}
      </div>
    </section>
  );
}
