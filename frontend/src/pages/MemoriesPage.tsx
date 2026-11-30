import { useCallback, useEffect, useMemo, useState } from "react";
import { BrainCircuit, Check, DatabaseZap, Pencil, Plus, RefreshCw, Save, Trash2, X } from "lucide-react";
import { createMemory, deleteMemory, listMemories, updateMemory } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { memoryCategoryLabels } from "@/lib/telemetry";
import { cn } from "@/lib/utils";
import type { MemoryCategory, UserMemoryItem } from "@/types/api";

type Filter = MemoryCategory | "all";
const filters: Array<{ id: Filter; label: string }> = [
  { id: "all", label: "全部" },
  ...Object.entries(memoryCategoryLabels).map(([id, label]) => ({ id: id as MemoryCategory, label })),
];

export function MemoriesPage() {
  const [memories, setMemories] = useState<UserMemoryItem[]>([]);
  const [filter, setFilter] = useState<Filter>("all");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [newCategory, setNewCategory] = useState<MemoryCategory>("preference");
  const [newContent, setNewContent] = useState("");
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editContent, setEditContent] = useState("");
  const [busyId, setBusyId] = useState<number | "create" | null>(null);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const rows = await listMemories(filter === "all" ? undefined : filter);
      // M4-A list is active-only; retain memories paused during this page visit so
      // the toggle remains reversible without pretending the API returned them.
      setMemories((current) => [
        ...rows,
        ...current.filter((item) => !item.is_active && (filter === "all" || item.category === filter) && !rows.some((row) => row.id === item.id)),
      ]);
    }
    catch (reason) { setError(reason instanceof Error ? reason.message : "长期记忆加载失败"); }
    finally { setLoading(false); }
  }, [filter]);
  useEffect(() => { void load(); }, [load]);

  const activeCount = useMemo(() => memories.filter((item) => item.is_active).length, [memories]);

  async function addMemory() {
    const content = newContent.trim();
    if (!content) return;
    setBusyId("create"); setError(null);
    try {
      const created = await createMemory({ category: newCategory, content });
      if (filter === "all" || filter === created.category) setMemories((items) => [created, ...items]);
      setNewContent(""); setShowCreate(false);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "新增记忆失败"); }
    finally { setBusyId(null); }
  }

  async function toggleMemory(item: UserMemoryItem) {
    setBusyId(item.id); setError(null);
    try {
      const updated = await updateMemory(item.id, { is_active: !item.is_active });
      setMemories((items) => items.map((memory) => memory.id === item.id ? updated : memory));
    } catch (reason) { setError(reason instanceof Error ? reason.message : "记忆状态更新失败"); }
    finally { setBusyId(null); }
  }

  async function saveMemory(item: UserMemoryItem) {
    const content = editContent.trim();
    if (!content) return;
    setBusyId(item.id); setError(null);
    try {
      const updated = await updateMemory(item.id, { content });
      setMemories((items) => items.map((memory) => memory.id === item.id ? updated : memory));
      setEditingId(null);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "记忆保存失败"); }
    finally { setBusyId(null); }
  }

  async function removeMemory(item: UserMemoryItem) {
    if (!window.confirm("确定永久删除这条长期记忆吗？此操作不可撤销。")) return;
    setBusyId(item.id); setError(null);
    try { await deleteMemory(item.id); setMemories((items) => items.filter((memory) => memory.id !== item.id)); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "删除记忆失败"); }
    finally { setBusyId(null); }
  }

  return <section className="min-h-0 flex-1 overflow-y-auto bg-slate-50 p-5 sm:p-8">
    <div className="mx-auto max-w-6xl">
      <div className="mb-6 flex flex-wrap items-start justify-between gap-4"><div><div className="flex items-center gap-2"><h2 className="text-xl font-semibold text-slate-900">长期记忆</h2><Badge variant="info">{activeCount} 条生效中</Badge></div><p className="mt-1 text-sm text-slate-500">管理仅属于当前账号的跨会话稳定信息。</p></div><Button onClick={() => setShowCreate((value) => !value)}><Plus className="size-4" />新增记忆</Button></div>

      <div className="mb-5 flex gap-3 rounded-2xl border border-sky-200 bg-gradient-to-r from-sky-50 to-indigo-50 p-5 text-sky-950"><span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-white text-sky-700 shadow-sm"><BrainCircuit className="size-5" /></span><div><h3 className="text-sm font-semibold">跨会话长期生效，作为 Prompt Prefix Layer 2 注入</h3><p className="mt-1 text-sm leading-6 text-sky-800/80">这些记忆在新建会话后仍会保留，并注入 Agent 提示词前缀的第 2 层。系统也会在对话完成后自动提炼稳定偏好、关注标的与业务约束；你可以随时编辑、暂停或删除。</p></div></div>

      <div className="mb-4 flex flex-wrap items-center justify-between gap-3"><div className="flex flex-wrap gap-2">{filters.map((item) => <button key={item.id} type="button" onClick={() => setFilter(item.id)} className={cn("rounded-full border px-3 py-1.5 text-sm font-medium transition", filter === item.id ? "border-slate-900 bg-slate-900 text-white" : "border-slate-200 bg-white text-slate-600 hover:border-teal-300 hover:text-teal-700")}>{item.label}</button>)}</div><Button variant="outline" onClick={() => void load()} disabled={loading}><RefreshCw className={cn("size-4", loading && "animate-spin")} />刷新</Button></div>

      {showCreate && <Card className="mb-4 border-teal-200 p-5"><div className="mb-3 flex items-center justify-between"><h3 className="text-sm font-semibold text-slate-800">新增一条长期记忆</h3><Button variant="ghost" size="icon" onClick={() => setShowCreate(false)} aria-label="关闭新增表单"><X className="size-4" /></Button></div><div className="grid gap-3 md:grid-cols-[220px_1fr]"><label className="text-xs font-medium text-slate-600">记忆分类<select value={newCategory} onChange={(event) => setNewCategory(event.target.value as MemoryCategory)} className="mt-1.5 h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm outline-none focus:border-teal-600">{Object.entries(memoryCategoryLabels).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label><label className="text-xs font-medium text-slate-600">记忆内容<textarea value={newContent} onChange={(event) => setNewContent(event.target.value)} maxLength={4000} rows={3} placeholder="例如：优先使用简洁的风险摘要，并明确列出监管依据。" className="mt-1.5 w-full resize-y rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm leading-6 outline-none focus:border-teal-600 focus:ring-2 focus:ring-teal-100" /></label></div><div className="mt-3 flex justify-end"><Button onClick={() => void addMemory()} disabled={!newContent.trim() || busyId === "create"}>{busyId === "create" ? <RefreshCw className="size-4 animate-spin" /> : <Check className="size-4" />}保存记忆</Button></div></Card>}

      {error && <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">{error}</div>}
      {loading ? <div className="py-16 text-center text-sm text-slate-400"><RefreshCw className="mx-auto mb-2 size-5 animate-spin" />正在读取长期记忆…</div> : memories.length ? <div className="grid gap-4 lg:grid-cols-2">{memories.map((item) => <Card key={item.id} className={cn("p-5 transition", !item.is_active && "bg-slate-50 opacity-75")}><div className="mb-3 flex flex-wrap items-center justify-between gap-2"><div className="flex flex-wrap gap-2"><Badge variant="info">{memoryCategoryLabels[item.category]}</Badge><Badge variant={item.source_session_id ? "default" : "success"}>{item.source_session_id ? `会话 #${item.source_session_id} 自动提炼` : "手动添加"}</Badge></div><button type="button" role="switch" aria-checked={item.is_active} aria-label={item.is_active ? "暂停此记忆" : "启用此记忆"} disabled={busyId === item.id} onClick={() => void toggleMemory(item)} className={cn("relative h-6 w-11 rounded-full transition", item.is_active ? "bg-teal-600" : "bg-slate-300")}><span className={cn("absolute top-0.5 size-5 rounded-full bg-white shadow-sm transition", item.is_active ? "left-[22px]" : "left-0.5")} /></button></div>
        {editingId === item.id ? <textarea autoFocus value={editContent} maxLength={4000} rows={4} onChange={(event) => setEditContent(event.target.value)} className="w-full resize-y rounded-lg border border-teal-300 bg-white px-3 py-2 text-sm leading-6 outline-none ring-2 ring-teal-100" /> : <p className="min-h-16 whitespace-pre-wrap text-sm leading-6 text-slate-700">{item.content}</p>}
        <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3"><p className="text-xs text-slate-400">更新于 {new Date(item.updated_at).toLocaleString("zh-CN")}</p><div className="flex gap-1">{editingId === item.id ? <><Button variant="ghost" size="sm" onClick={() => setEditingId(null)}>取消</Button><Button size="sm" onClick={() => void saveMemory(item)} disabled={!editContent.trim() || busyId === item.id}><Save className="size-3.5" />保存</Button></> : <Button variant="ghost" size="sm" onClick={() => { setEditingId(item.id); setEditContent(item.content); }}><Pencil className="size-3.5" />编辑</Button>}<Button variant="danger" size="icon" onClick={() => void removeMemory(item)} disabled={busyId === item.id} aria-label="删除记忆"><Trash2 className="size-4" /></Button></div></div>
      </Card>)}</div> : <div className="rounded-2xl border border-dashed border-slate-300 bg-white py-16 text-center text-slate-400"><DatabaseZap className="mx-auto mb-3 size-8" /><p className="text-sm">当前分类暂无长期记忆</p><button type="button" onClick={() => setShowCreate(true)} className="mt-2 text-sm font-medium text-teal-700 hover:underline">新增第一条记忆</button></div>}
    </div>
  </section>;
}
