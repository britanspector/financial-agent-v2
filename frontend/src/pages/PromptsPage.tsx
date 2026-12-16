import { useEffect, useMemo, useState } from "react";
import { BookOpen, ChevronDown, Copy, GitCompareArrows, LoaderCircle, RefreshCw, Search } from "lucide-react";
import { createPromptVersion, listPrompts, promotePromptVersion } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { lineDiffSummary, promptFamilyLabel, promptLabelMeta } from "@/lib/governanceHelpers";
import { cn } from "@/lib/utils";
import type { PromptFamilyOut, PromptLabel, PromptTemplateOut } from "@/types/api";

const timestamp = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
const releaseLabels = ["draft", "staging", "production"] as const;

function VersionMeta({ version }: { version: PromptTemplateOut }) {
  return <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
    <span>创建人 {version.created_by ?? "系统"}</span>
    <time dateTime={version.created_at}>{timestamp.format(new Date(version.created_at))}</time>
    <span title={version.sha256} className="font-mono">SHA256 {version.sha256.slice(0, 12)}…</span>
  </div>;
}

function PromptContent({ content }: { content: string }) {
  const [notice, setNotice] = useState("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(content);
      setNotice("已复制");
    } catch {
      setNotice("复制失败，可手动选中文本");
    }
  }
  return <div className="min-w-0 space-y-2">
    <div className="flex items-center justify-end gap-2">
      <span role="status" className="text-xs text-slate-500">{notice}</span>
      <Button size="sm" variant="ghost" onClick={() => void copy()}><Copy className="size-3.5" />复制</Button>
    </div>
    <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-slate-950 p-3 text-xs leading-5 text-slate-200">{content}</pre>
  </div>;
}

function DiffBadges({ prev, next }: { prev: string; next: string }) {
  const diff = useMemo(() => lineDiffSummary(prev, next), [prev, next]);
  return <span className="inline-flex flex-wrap gap-1.5">
    <Badge variant="success">新增 {diff.added} 行</Badge>
    <Badge variant="danger">删除 {diff.removed} 行</Badge>
    <Badge variant="info">修改 {diff.changed} 行</Badge>
  </span>;
}

function PromptFamilyPanel({ family, busy, onSave, onFilterTraces }: {
  family: PromptFamilyOut;
  busy: boolean;
  onSave: (action: () => Promise<PromptTemplateOut>) => Promise<PromptTemplateOut | undefined>;
  onFilterTraces: (promptVersion: string) => void;
}) {
  const versions = useMemo(() => [...family.versions].sort((a, b) => b.version - a.version), [family.versions]);
  const { production, name } = family;
  const initialVersion = production ?? versions[0];
  const [baseVersion, setBaseVersion] = useState(initialVersion);
  const [content, setContent] = useState(initialVersion?.content ?? "");
  const [description, setDescription] = useState("");
  const [label, setLabel] = useState<Exclude<PromptLabel, "archived">>("draft");
  const [viewedVersion, setViewedVersion] = useState<PromptTemplateOut | null>(null);

  async function publish() {
    if (busy || !content.trim()) return;
    if (label === "production" && !window.confirm(`发布 ${name} 的新版本并立即线上生效？`)) return;
    const version = await onSave(() => createPromptVersion(name, {
      content, description: description.trim(), label, model_config: baseVersion?.model_config_json,
    }));
    if (version) {
      setBaseVersion(version);
      setDescription("");
      setLabel("draft");
    }
  }

  function promote(version: PromptTemplateOut) {
    if (busy || !window.confirm(`将 ${name} v${version.version} 设为线上生效？${production ? `当前线上 v${production.version} 将归档。` : ""}`)) return;
    void onSave(() => promotePromptVersion(name, version.version, { label: "production" }));
  }

  return <div className="min-w-0 space-y-4">
    <Card className="space-y-3 border-emerald-200 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-semibold text-slate-900">{promptFamilyLabel(name)}</h3>
        <span className="break-all font-mono text-xs text-slate-500">{name}</span>
        {production && <Badge variant="success">线上生效 · v{production.version}</Badge>}
      </div>
      {production ? <>
        <VersionMeta version={production} />
        <details key={production.id} className="group">
          <summary className="flex cursor-pointer items-center gap-1 text-sm font-medium text-emerald-800">
            <ChevronDown className="size-4 group-open:rotate-180" />线上 Prompt 内容
          </summary>
          <PromptContent content={production.content} />
        </details>
      </> : <p className="text-sm text-slate-500">暂无线上的版本</p>}
    </Card>

    <Card className="space-y-4 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-slate-900">发布新版本</h3>
        {baseVersion && <Badge>基于 v{baseVersion.version}</Badge>}
      </div>
      <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); void publish(); }}>
        <label className="block space-y-1 text-sm font-medium text-slate-700">
          <span>Prompt 内容</span>
          <textarea required spellCheck={false} rows={8} value={content} onChange={(event) => setContent(event.target.value)}
            disabled={busy} className="w-full rounded-lg border border-slate-200 bg-white p-3 font-mono text-xs leading-5 outline-none focus:border-indigo-400 focus:ring-2 focus:ring-indigo-100" />
        </label>
        <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
          <label className="space-y-1 text-sm font-medium text-slate-700">
            <span>版本说明</span>
            <Input value={description} maxLength={255} disabled={busy} onChange={(event) => setDescription(event.target.value)} />
          </label>
          <label className="space-y-1 text-sm font-medium text-slate-700">
            <span>发布标签</span>
            <select value={label} disabled={busy} onChange={(event) => setLabel(event.target.value as typeof label)}
              className="block h-10 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm">
              {releaseLabels.map((item) => <option key={item} value={item}>
                {item === "production" ? "线上生效（热更新）" : promptLabelMeta(item).label}
              </option>)}
            </select>
          </label>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2 text-xs text-slate-500">
            <span>{production ? `对比线上 v${production.version}` : "暂无线上基线"}</span>
            <DiffBadges prev={production?.content ?? ""} next={content} />
          </div>
          <Button type="submit" size="sm" disabled={busy || !content.trim()}>发布新版本</Button>
        </div>
      </form>
    </Card>

    <Card className="overflow-hidden">
      <h3 className="border-b border-slate-100 px-4 py-3 text-sm font-semibold text-slate-900">版本历史</h3>
      {versions.length === 0 && <p className="p-4 text-sm text-slate-500">暂无版本</p>}
      <ul className="divide-y divide-slate-100">
        {versions.map((version) => {
          const meta = promptLabelMeta(version.label);
          return <li key={version.id} className="space-y-2 p-4">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-sm font-semibold text-slate-900">v{version.version}</span>
              <Badge variant={meta.variant}>{meta.label}</Badge>
            </div>
            {version.description && <p className="break-words text-sm text-slate-700">{version.description}</p>}
            <VersionMeta version={version} />
            <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="outline" onClick={() => setViewedVersion(version)}>
                <GitCompareArrows className="size-3.5" />查看内容 / 对比线上
              </Button>
              {version.label !== "production" && <Button size="sm" variant="outline" className="text-emerald-700" disabled={busy}
                onClick={() => promote(version)}>设为线上生效</Button>}
              <Button size="sm" variant="ghost" onClick={() => onFilterTraces(`${name}:${version.version}`)}>
                <Search className="size-3.5" />按此版本筛 Trace
              </Button>
            </div>
          </li>;
        })}
      </ul>
    </Card>

    {viewedVersion && <ModalDialog title={`${name} v${viewedVersion.version}`} subtitle={`SHA256 ${viewedVersion.sha256}`}
      className="max-w-5xl" onClose={() => setViewedVersion(null)}>
      <div className="space-y-4 p-5">
        {production && viewedVersion.id !== production.id ? <>
          <DiffBadges prev={production.content} next={viewedVersion.content} />
          <div className="grid gap-4 md:grid-cols-2">
            <div className="min-w-0"><h3 className="text-sm font-medium">线上 v{production.version}</h3><PromptContent content={production.content} /></div>
            <div className="min-w-0"><h3 className="text-sm font-medium">所选 v{viewedVersion.version}</h3><PromptContent content={viewedVersion.content} /></div>
          </div>
        </> : <PromptContent content={viewedVersion.content} />}
        <div className="flex justify-end">
          <Button size="sm" disabled={busy} onClick={() => {
            setBaseVersion(viewedVersion);
            setContent(viewedVersion.content);
            setViewedVersion(null);
          }}>以此版本为底稿</Button>
        </div>
      </div>
    </ModalDialog>}
  </div>;
}

export function PromptsPage({ onFilterTraces }: { onFilterTraces: (promptVersion: string) => void }) {
  const [families, setFamilies] = useState<PromptFamilyOut[]>([]);
  const [selectedName, setSelectedName] = useState<string>();
  const [busy, setBusy] = useState(true);
  const [notice, setNotice] = useState<{ text: string; error?: boolean }>();
  const selected = families.find((family) => family.name === selectedName) ?? families[0];

  async function refresh(signal?: AbortSignal) {
    setBusy(true);
    setNotice(undefined);
    try {
      const next = await listPrompts(signal);
      if (!signal?.aborted) setFamilies(next);
    } catch (error) {
      if (!signal?.aborted) setNotice({ error: true, text: error instanceof Error ? error.message : "Prompt 列表加载失败" });
    } finally {
      if (!signal?.aborted) setBusy(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, []);

  async function save(action: () => Promise<PromptTemplateOut>) {
    setBusy(true);
    setNotice(undefined);
    try {
      const version = await action();
      setFamilies((previous) => previous.map((family) => {
        if (family.name !== version.name) return family;
        const production = version.label === "production" ? version : family.production;
        const others = family.versions.filter((item) => item.id !== version.id).map((item) =>
          version.label === "production" && item.label === "production" ? { ...item, label: "archived" as const } : item,
        );
        return { ...family, production, versions: [version, ...others] };
      }));
      try {
        setFamilies(await listPrompts());
        setNotice({ text: `已保存 ${version.name} v${version.version} · ${promptLabelMeta(version.label).label}` });
      } catch {
        setNotice({ text: `已保存 ${version.name} v${version.version}，列表刷新失败，请重试刷新。`, error: true });
      }
      return version;
    } catch (error) {
      setNotice({ text: error instanceof Error ? error.message : "Prompt 版本保存失败", error: true });
    } finally {
      setBusy(false);
    }
  }

  return <section className="min-w-0 flex-1 overflow-auto bg-slate-50 px-4 py-6 sm:px-8">
    <div className="mx-auto max-w-[1320px] space-y-5">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-xl font-semibold text-slate-900"><BookOpen className="size-5 text-indigo-700" />Prompt 管理</h2>
        <Button variant="outline" size="sm" disabled={busy} onClick={() => void refresh()}>
          {busy ? <LoaderCircle className="size-4 animate-spin" /> : <RefreshCw className="size-4" />}刷新
        </Button>
      </header>
      {notice && <p role={notice.error ? "alert" : "status"} className={cn("rounded-lg p-3 text-sm", notice.error ? "bg-rose-50 text-rose-700" : "bg-emerald-50 text-emerald-800")}>{notice.text}</p>}
      {!selected ? <Card className="p-6 text-center text-sm text-slate-500">
        {busy ? "正在加载 Prompt…" : notice?.error ? "Prompt 列表不可用" : "暂无 Prompt"}
      </Card> : <div className="grid items-start gap-5 lg:grid-cols-[minmax(230px,0.55fr)_minmax(0,1.45fr)]">
        <Card className="min-w-0 divide-y divide-slate-100 overflow-hidden">
          <h3 className="px-4 py-3 text-sm font-semibold text-slate-900">Prompt 家族</h3>
          {families.map((family) => <button key={family.name} type="button" aria-pressed={selected.name === family.name}
            disabled={busy} onClick={() => setSelectedName(family.name)}
            className={cn("block w-full space-y-2 px-4 py-3 text-left hover:bg-slate-50", selected.name === family.name && "bg-indigo-50")}>
            <span className="flex flex-wrap items-center gap-2">
              <span className="mr-auto text-sm font-medium text-slate-900">{promptFamilyLabel(family.name)}</span>
              {family.production && <Badge variant="success">v{family.production.version}</Badge>}
              <Badge>{family.versions.length} 个版本</Badge>
            </span>
            <span className="block truncate font-mono text-xs text-slate-500">{family.name}</span>
            {family.production && <span title={family.production.sha256} className="block truncate font-mono text-xs text-slate-500">
              SHA256 {family.production.sha256.slice(0, 12)}…
            </span>}
          </button>)}
        </Card>
        <PromptFamilyPanel key={selected.name} family={selected} busy={busy} onSave={save} onFilterTraces={onFilterTraces} />
      </div>}
    </div>
  </section>;
}
