import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Activity, ChevronDown, ChevronLeft, ChevronRight, Copy, LoaderCircle, RefreshCw, Search, ShieldCheck, ThumbsDown, ThumbsUp, Trash2, X } from "lucide-react";
import { cleanupTraces, createTraceScore, getTraceDetail, getTraceSummary, listTraces, runOnlineRedCheck } from "@/api/client";
import { AddToDatasetModal } from "@/components/AddToDatasetModal";
import { TracePlaygroundModal } from "@/components/TracePlaygroundModal";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { formatPromptVersionTag, promptVersionPairs, summarizeTraceScores } from "@/lib/governanceHelpers";
import { asTraceRecord, formatTraceJson, promptMessages, waterfallRows } from "@/lib/traceTree";
import { cn } from "@/lib/utils";
import type { AgentObservationOut, AgentTraceDetailOut, AgentTraceOut, FeedbackRating, TraceFilters, TraceListResponse, TraceScoreCreate, TraceScoreOut, TraceScoreSource, TraceSource, TraceStatus, TraceSummaryOut } from "@/types/api";

const sources: Record<TraceSource, string> = {
  chat: "对话", chat_stream: "流式对话", approval_resume: "审批恢复", eval: "评测",
};
const statuses: Record<TraceStatus, [string, "default" | "success" | "warning" | "danger" | "info"]> = {
  running: ["运行中", "info"],
  completed: ["已完成", "success"],
  pending_approval: ["待审批", "warning"],
  stopped_by_user: ["已停止", "default"],
  error: ["报错", "danger"],
};
const kinds = { span: "SPAN", generation: "LLM", event: "EVENT" };
const selectStyle = "h-9 rounded-md border border-slate-200 bg-white px-2 text-sm text-slate-700";
const pageSize = 50;
const integer = new Intl.NumberFormat("zh-CN");
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });
const timestamp = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
const scoreSources: Record<TraceScoreSource, string> = { user: "用户反馈", online_eval: "线上巡检", admin: "人工评分" };

function milliseconds(value: number) {
  return `${integer.format(Math.round(value))} ms`;
}

function TraceBadges({ trace }: { trace: AgentTraceOut }) {
  const [label, variant] = statuses[trace.status];
  return <>
    <Badge>{sources[trace.source]}</Badge><Badge variant={variant}>{label}</Badge>
    {trace.tags_json.includes("online_red_alert") && <Badge variant="danger">RED 告警</Badge>}
  </>;
}

function TraceMetrics({ summary }: { summary: TraceSummaryOut | null }) {
  const metrics = [
    ["总 Trace 数", summary && integer.format(summary.total_traces)],
    ["报错率", summary && percent.format(summary.error_rate)],
    ["Fallback 命中率", summary && percent.format(summary.fallback_rate)],
    ["P50 / P95 耗时", summary && `${milliseconds(summary.p50_latency_ms)} / ${milliseconds(summary.p95_latency_ms)}`],
    ["总 Token / Cache 命中率", summary && `${integer.format(summary.total_prompt_tokens + summary.total_completion_tokens)} / ${percent.format(summary.cache_hit_rate)}`],
    ["用户反馈（赞 / 踩）", summary?.feedback_up_count != null && summary.feedback_down_count != null
      ? <><span className="text-emerald-700">{integer.format(summary.feedback_up_count)}</span> / <span className="text-rose-700">{integer.format(summary.feedback_down_count)}</span></> : null],
    ["线上 RED 巡检（通过 / 告警）", summary?.online_red_checked_count != null && summary.online_red_fail_count != null
      ? <><span className="text-emerald-700">{integer.format(summary.online_red_checked_count - summary.online_red_fail_count)}</span> / <span className="text-rose-700">{integer.format(summary.online_red_fail_count)}</span></> : null],
  ] satisfies [string, ReactNode][];
  return <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 2xl:grid-cols-7">
    {metrics.map(([label, value]) => <Card key={label} className="p-4">
      <p className="text-xs font-medium text-slate-500">{label}</p>
      <p className="mt-2 text-lg font-semibold text-slate-900">{value ?? "—"}</p>
    </Card>)}
  </div>;
}

function CopyButton({ value }: { value: string }) {
  const [notice, setNotice] = useState("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setNotice("已复制");
    } catch {
      setNotice("复制失败，可手动选中文本");
    }
  }
  return <div className="flex items-center gap-2">
    <span className="text-xs text-slate-500" role="status">{notice}</span>
    <Button size="sm" variant="ghost" onClick={() => void copy()}><Copy className="size-3.5" />复制</Button>
  </div>;
}

function PayloadBlock({ label, value, collapsible = false }: { label: string; value: string; collapsible?: boolean }) {
  const body = <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-slate-950 p-3 text-xs leading-5 text-slate-200">{value}</pre>;
  return <div className="rounded-xl border border-slate-200 bg-white p-3">
    <div className="flex items-center justify-between gap-2">
      <h5 className="text-xs font-semibold text-slate-700">{label}</h5>
      <CopyButton value={value} />
    </div>
    {collapsible ? <details className="group">
      <summary className="mb-2 flex cursor-pointer items-center gap-1 text-xs text-indigo-700">
        <ChevronDown className="size-3.5 group-open:rotate-180" />
        <span className="group-open:hidden">展开原文</span><span className="hidden group-open:inline">折叠原文</span>
      </summary>
      {body}
    </details> : body}
  </div>;
}

function Fields({ items }: { items: [string, ReactNode][] }) {
  return <dl className="grid gap-3 sm:grid-cols-2">
    {items.map(([label, value]) => <div key={label} className="min-w-0">
      <dt className="text-xs text-slate-500">{label}</dt>
      <dd className="mt-0.5 break-words text-sm text-slate-800">{value ?? "—"}</dd>
    </div>)}
  </dl>;
}

function ObservationInspector({ item, captureEnabled }: { item: AgentObservationOut; captureEnabled: boolean }) {
  const [playgroundOpen, setPlaygroundOpen] = useState(false);
  const generation = item.obs_type === "generation";
  const messages = promptMessages(item.input_json);
  const raw = asTraceRecord(item.output_json)?.raw;
  const parsed = asTraceRecord(item.output_json)?.parsed;
  return <section className="space-y-3 border-t border-slate-100 p-4">
    <div className="flex flex-wrap items-center gap-2">
      <Badge variant={generation ? "info" : "default"}>{kinds[item.obs_type]}</Badge>
      <h4 className="break-all font-mono text-sm font-semibold text-slate-800">{item.name}</h4>
      <Badge variant={item.level === "ERROR" ? "danger" : item.level === "WARNING" ? "warning" : "default"}>{item.status}</Badge>
      {item.is_fallback && <Badge variant="warning">Fallback</Badge>}
      {generation && captureEnabled && messages.length > 0 && <Button size="sm" variant="outline"
        className="ml-auto text-indigo-700" onClick={() => setPlaygroundOpen(true)}>在 Playground 中重放</Button>}
    </div>
    <Fields items={[
      ["阶段", item.stage], ["相对开始 / 耗时", `${milliseconds(item.start_offset_ms)} / ${milliseconds(item.duration_ms)}`],
      ...(generation ? [
        ["请求模型", item.requested_model], ["实际模型", item.model], ["尝试序号", item.attempt_index],
        ["Prompt / Completion / Cached", `${item.prompt_tokens} / ${item.completion_tokens} / ${item.cached_tokens}`],
        ["Cache 命中率", percent.format(item.prompt_tokens ? item.cached_tokens / item.prompt_tokens : 0)],
      ] as [string, ReactNode][] : []),
    ]} />
    {item.error_message && <p role="alert" className="break-words rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{item.error_message}</p>}
    {generation ? <>
      {!captureEnabled ? <p className="rounded-lg bg-amber-50 p-3 text-sm text-amber-900">此 Trace 已关闭原文采集（trace_capture_payloads）。</p> : <>
        <h5 className="text-sm font-semibold text-slate-900">Prompt Messages</h5>
        {messages.length > 0 ? messages.map((message, index) =>
          <PayloadBlock key={index} label={message.role} value={message.content} collapsible />,
        ) : <p className="text-sm text-slate-500">无可显示的 Prompt Messages</p>}
        {item.input_json !== null && <PayloadBlock label="请求参数 / JSON" value={formatTraceJson(
          Object.fromEntries(Object.entries(asTraceRecord(item.input_json) ?? {}).filter(([key]) => key !== "messages")),
        )} collapsible />}
        {item.output_json === null ? <p className="text-sm text-slate-500">无原始模型输出</p> :
          <PayloadBlock label="Raw Model Output" value={formatTraceJson(raw ?? item.output_json)} />}
        {parsed !== undefined && <PayloadBlock label="解析后的 JSON" value={formatTraceJson(parsed)} collapsible />}
      </>}
    </> : <>
      {item.input_json !== null && <PayloadBlock label="输入 / JSON" value={formatTraceJson(item.input_json)} collapsible />}
      {item.output_json !== null && <PayloadBlock label="输出 / JSON" value={formatTraceJson(item.output_json)} collapsible />}
    </>}
    {Object.keys(item.metadata_json).length > 0 && <PayloadBlock label="Observation 元数据" value={formatTraceJson(item.metadata_json)} collapsible />}
    {playgroundOpen && <TracePlaygroundModal observation={item} onClose={() => setPlaygroundOpen(false)} />}
  </section>;
}

interface TraceLinks {
  canOpenSession: (sessionId: number) => boolean;
  onOpenSession: (sessionId: number, messageId: number | null) => void;
  onOpenEval: (runId: number, caseResultId: number | null) => void;
  onOpenDataset?: () => void;
}

function ScoreRow({ score, latest }: { score: TraceScoreOut; latest: boolean }) {
  const feedback = score.source === "user" && score.name === "user_feedback";
  const redCheck = score.source === "online_eval" && score.name === "online_red_check";
  return <li className="space-y-1.5 px-3 py-2.5">
    <div className="flex flex-wrap items-center gap-2">
      <Badge>{scoreSources[score.source]}</Badge>
      {feedback && (score.string_value === "thumbs_up" ? <Badge variant="success"><ThumbsUp className="mr-1 size-3" />点赞</Badge>
        : <Badge variant="danger"><ThumbsDown className="mr-1 size-3" />点踩</Badge>)}
      {redCheck && <Badge variant={score.string_value === "RED_FAIL" ? "danger" : "success"}>{score.string_value}</Badge>}
      {!feedback && !redCheck && <span className="break-all text-sm font-medium text-slate-800">{score.name}</span>}
      {!feedback && !redCheck && score.value !== null && <Badge variant="info">{score.value}</Badge>}
      {!feedback && !redCheck && score.string_value && <Badge className="break-all">{score.string_value}</Badge>}
      {latest && <span className="text-xs text-slate-500">最新</span>}
      <span className="ml-auto break-words text-xs text-slate-500">
        {score.created_by_username && `${score.created_by_username} · `}{timestamp.format(new Date(score.created_at))}
      </span>
    </div>
    {score.comment && <p className="whitespace-pre-wrap break-words text-sm text-slate-700">{score.comment}</p>}
  </li>;
}

function TraceScores({ scores, onSave, busy }: {
  scores: readonly TraceScoreOut[];
  onSave: (payload: TraceScoreCreate) => Promise<boolean>;
  busy: boolean;
}) {
  const [name, setName] = useState("");
  const [numeric, setNumeric] = useState("");
  const [text, setText] = useState("");
  const [comment, setComment] = useState("");
  const { latestFeedback, latestRedCheck, otherScores } = summarizeTraceScores(scores);
  const featured = [latestFeedback, latestRedCheck].filter((score) => score !== undefined);
  const overviewIds = new Set([...featured, ...otherScores].map((score) => score.id));
  const history = scores.filter((score) => !overviewIds.has(score.id));
  const value = numeric === "" ? null : Number(numeric);
  const valid = Boolean(name.trim()) && (value === null || Number.isFinite(value));

  async function save() {
    if (busy || !valid) return;
    if (await onSave({ name: name.trim(), value, string_value: text.trim() || null, comment: comment.trim() })) {
      setName("");
      setNumeric("");
      setText("");
      setComment("");
    }
  }

  return <section className="space-y-3 border-b border-slate-100 p-4">
    <h4 className="text-sm font-semibold text-slate-900">评分与反馈（Scores）</h4>
    {scores.length > 0 ? <ul className="divide-y divide-slate-100 rounded-lg border border-slate-200">
      {featured.map((score) => <ScoreRow key={score.id} score={score} latest />)}
      {[...history, ...otherScores].map((score) => <ScoreRow key={score.id} score={score} latest={false} />)}
    </ul> : <p className="text-sm text-slate-500">暂无评分与反馈</p>}
    <details className="group rounded-lg border border-slate-200 bg-slate-50 p-3">
      <summary className="flex cursor-pointer items-center gap-1 text-sm font-medium text-indigo-700">
        <ChevronDown className="size-4 group-open:rotate-180" />添加人工评分
      </summary>
      <form className="mt-3 grid gap-2 sm:grid-cols-2" onSubmit={(event) => { event.preventDefault(); void save(); }}>
        <label className="space-y-1 text-xs font-medium text-slate-600">
          <span>评分名称</span><Input required maxLength={80} value={name} disabled={busy} onChange={(event) => setName(event.target.value)} />
        </label>
        <label className="space-y-1 text-xs font-medium text-slate-600">
          <span>数值（选填）</span><Input type="number" step="any" value={numeric} disabled={busy} onChange={(event) => setNumeric(event.target.value)} />
        </label>
        <label className="space-y-1 text-xs font-medium text-slate-600">
          <span>文本值（选填）</span><Input maxLength={64} value={text} disabled={busy} onChange={(event) => setText(event.target.value)} />
        </label>
        <label className="space-y-1 text-xs font-medium text-slate-600">
          <span>备注（选填）</span><Input value={comment} disabled={busy} onChange={(event) => setComment(event.target.value)} />
        </label>
        <Button size="sm" type="submit" className="justify-self-start" disabled={busy || !valid}>保存评分</Button>
      </form>
    </details>
  </section>;
}

function TraceDetail({ trace, canOpenSession, onOpenSession, onOpenEval, onOpenDataset, onScoresChanged }: TraceLinks & {
  trace: AgentTraceDetailOut;
  onScoresChanged: () => void;
}) {
  const rows = useMemo(() => waterfallRows(trace.observations, trace.total_latency_ms), [trace]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [curating, setCurating] = useState(false);
  const [scoring, setScoring] = useState<"red" | "admin" | null>(null);
  const [scoreError, setScoreError] = useState("");
  const selected = trace.observations.find((item) => item.observation_id === selectedId)
    ?? trace.observations.find((item) => item.obs_type === "generation") ?? rows[0]?.observation;
  const { session_id: sessionId, message_id: messageId, eval_run_id: runId, eval_case_result_id: caseResultId } = trace;
  const route = trace.metadata_json.actual_route ?? trace.metadata_json.route;
  const promptVersions = promptVersionPairs(trace.prompt_versions_json);

  async function scoreTrace(payload?: TraceScoreCreate) {
    if (scoring) return false;
    setScoring(payload ? "admin" : "red");
    setScoreError("");
    try {
      if (payload) await createTraceScore(trace.trace_id, payload);
      else await runOnlineRedCheck(trace.trace_id);
      onScoresChanged();
      return true;
    } catch (error) {
      setScoreError(error instanceof Error ? error.message : "评分请求失败");
      return false;
    } finally {
      setScoring(null);
    }
  }

  return <Card className="min-w-0 overflow-hidden">
    <header className="space-y-3 border-b border-slate-100 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="mr-auto break-all text-base font-semibold text-slate-900">{trace.name}</h3>
        <TraceBadges trace={trace} />
        <Button size="sm" variant="outline" disabled={scoring !== null} onClick={() => void scoreTrace()}>
          {scoring === "red" ? <LoaderCircle className="size-4 animate-spin" /> : <ShieldCheck className="size-4" />}
          {scoring === "red" ? "正在巡检…" : "立即 RED 巡检"}
        </Button>
        <Button size="sm" variant="outline" onClick={() => setCurating(true)}>加入评测集</Button>
      </div>
      {promptVersions.length > 0 && <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-xs text-slate-500">Prompt 快照</span>
        {promptVersions.map(([name, version]) => <Badge key={name} variant="info" className="font-mono">{formatPromptVersionTag(name, version)}</Badge>)}
      </div>}
      <Fields items={[
        ["Trace ID", <span className="font-mono text-xs">{trace.trace_id}</span>],
        ["路由", typeof route === "string" ? route : null],
        ["开始时间", timestamp.format(new Date(trace.started_at))],
        ["耗时 / LLM 耗时", `${milliseconds(trace.total_latency_ms)} / ${milliseconds(trace.llm_latency_ms)}`],
        ["用户 / 角色", [trace.username, trace.user_role].filter(Boolean).join(" · ") || null],
        ["线程 ID", trace.thread_id],
        ["会话 / 消息", sessionId === null ? null : canOpenSession(sessionId) ? (
          <button className="text-indigo-700 hover:underline" onClick={() => onOpenSession(sessionId, messageId)}>会话 #{sessionId}{messageId !== null && ` · 消息 #${messageId}`}</button>
        ) : `#${sessionId}${messageId !== null ? ` / #${messageId}` : ""}`],
        ["评测运行 / 用例", runId === null ? null : (
          <button className="text-indigo-700 hover:underline" onClick={() => onOpenEval(runId, caseResultId)}>
            运行 #{runId}{caseResultId !== null && ` · 用例 #${caseResultId}`}
          </button>
        )],
        ...(trace.approval_request_id === null ? [] : [["审批", `#${trace.approval_request_id}`] as [string, ReactNode]]),
      ]} />
      {trace.error_message && <p role="alert" className="break-words rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{trace.error_message}</p>}
    </header>
    {scoreError && <p role="alert" className="mx-4 mt-3 rounded-lg bg-rose-50 p-3 text-sm text-rose-700">{scoreError}</p>}
    <TraceScores scores={trace.scores ?? []} busy={scoring !== null} onSave={scoreTrace} />
    <section aria-label="执行瀑布图" className="p-4">
      <h4 className="mb-2 text-sm font-semibold text-slate-900">执行瀑布图</h4>
      {rows.length === 0 ? <p className="text-sm text-slate-500">此 Trace 暂无 Observation</p> :
        <div className="max-h-[410px] overflow-auto rounded-lg border border-slate-200">
          {rows.map(({ observation: item, depth, startPct, widthPct, fallbackBadge }) =>
            <button key={item.observation_id} type="button" aria-pressed={item.observation_id === selected?.observation_id}
              onClick={() => setSelectedId(item.observation_id)}
              className={cn("grid w-full min-w-[360px] grid-cols-[minmax(0,1.6fr)_minmax(50px,1fr)_60px] items-center gap-2 border-b border-slate-100 px-2 py-2 text-left last:border-0 hover:bg-slate-50", item.observation_id === selected?.observation_id && "bg-indigo-50")}
              title={item.name}>
              <span className="flex min-w-0 items-center gap-1.5" style={{ paddingLeft: Math.min(depth, 8) * 10 }}>
                <Badge variant={item.level === "ERROR" ? "danger" : item.obs_type === "generation" ? "info" : "default"}>{kinds[item.obs_type]}</Badge>
                <span className="truncate font-mono text-xs text-slate-800">{item.name}</span>
                {fallbackBadge && <Badge variant="warning">{fallbackBadge}</Badge>}
              </span>
              <span className="relative h-2 overflow-hidden rounded bg-slate-100" aria-hidden="true">
                <span className={cn("absolute h-full min-w-[2px] rounded", item.level === "ERROR" ? "bg-rose-500" : fallbackBadge ? "bg-amber-500" : item.obs_type === "generation" ? "bg-indigo-500" : "bg-slate-400")}
                  style={{ left: `min(${startPct}%, calc(100% - 2px))`, width: `${widthPct}%` }} />
              </span>
              <span className="text-right font-mono text-xs text-slate-500">{milliseconds(item.duration_ms)}</span>
            </button>,
          )}
        </div>}
    </section>
    {selected && <ObservationInspector key={selected.observation_id} item={selected} captureEnabled={trace.metadata_json.capture_payloads !== false} />}
    {curating && <AddToDatasetModal traceId={trace.trace_id} onClose={() => setCurating(false)} onOpenDataset={onOpenDataset} />}
  </Card>;
}

export function TracesPage({
  selectedTraceId, onSelectTrace, retentionDays, initialPromptVersion, ...links
}: TraceLinks & { selectedTraceId: string | null; onSelectTrace: (id: string) => void; retentionDays?: number; initialPromptVersion?: string }) {
  const [filters, setFilters] = useState<TraceFilters>({ days: 7, limit: pageSize, offset: 0, prompt_version: initialPromptVersion });
  const [promptVersion, setPromptVersion] = useState(initialPromptVersion ?? "");
  const [query, setQuery] = useState("");
  const [revision, setRevision] = useState(0);
  const [summary, setSummary] = useState<TraceSummaryOut | null>(null);
  const [list, setList] = useState<TraceListResponse | null>(null);
  const [detail, setDetail] = useState<AgentTraceDetailOut | null>(null);
  const [summaryError, setSummaryError] = useState("");
  const [listError, setListError] = useState("");
  const [detailError, setDetailError] = useState("");
  const [cleanupNotice, setCleanupNotice] = useState<{ text: string; error?: boolean }>();
  const [cleaning, setCleaning] = useState(false);
  const days = filters.days ?? 7;
  const offset = filters.offset ?? 0;

  useEffect(() => {
    const controller = new AbortController();
    setSummaryError("");
    void getTraceSummary(days, controller.signal).then(setSummary, (error: Error) => {
      if (!controller.signal.aborted) setSummaryError(error.message);
    });
    return () => controller.abort();
  }, [days, revision]);

  useEffect(() => {
    const controller = new AbortController();
    setList(null);
    setListError("");
    void listTraces(filters, controller.signal).then(setList, (error: Error) => {
      if (!controller.signal.aborted) setListError(error.message);
    });
    return () => controller.abort();
  }, [filters, revision]);

  useEffect(() => {
    if (!selectedTraceId) return;
    const controller = new AbortController();
    setDetailError("");
    void getTraceDetail(selectedTraceId, controller.signal).then((result) => {
      if (!controller.signal.aborted) setDetail(result);
    }, (error: Error) => {
      if (!controller.signal.aborted) setDetailError(error.message);
    });
    return () => controller.abort();
  }, [selectedTraceId, revision]);

  function filter(values: TraceFilters) {
    setFilters((previous) => ({ ...previous, ...values, offset: 0 }));
  }

  async function cleanup() {
    if (!window.confirm(`删除超过保留期限${retentionDays ? `（${retentionDays} 天）` : ""}的 Trace 和 Observation？`)) return;
    setCleaning(true);
    setCleanupNotice(undefined);
    try {
      const result = await cleanupTraces();
      setCleanupNotice({ text: `已清理 ${result.deleted_traces} 条 Trace、${result.deleted_observations} 条 Observation，保留 ${result.retention_days} 天` });
      setFilters((previous) => ({ ...previous, offset: 0 }));
      setRevision((current) => current + 1);
    } catch (error) {
      setCleanupNotice({ text: error instanceof Error ? error.message : "清理失败", error: true });
    } finally {
      setCleaning(false);
    }
  }

  return <section className="min-w-0 flex-1 overflow-auto bg-slate-50 px-4 py-6 sm:px-8">
    <div className="mx-auto max-w-[1560px] space-y-5">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-xl font-semibold text-slate-900"><Activity className="size-5 text-indigo-700" />观测中心</h2>
        <Button variant="outline" disabled={cleaning} onClick={() => void cleanup()}>
          {cleaning ? <LoaderCircle className="size-4 animate-spin" /> : <Trash2 className="size-4" />}清理过期数据
        </Button>
      </header>
      {cleanupNotice && <p role={cleanupNotice.error ? "alert" : "status"} className={cn("rounded-lg p-3 text-sm", cleanupNotice.error ? "bg-rose-50 text-rose-700" : "bg-emerald-50 text-emerald-800")}>{cleanupNotice.text}</p>}
      {summaryError && <p role="alert" className="text-sm text-rose-700">{summaryError}</p>}
      <TraceMetrics summary={summary} />
      <Card className="flex flex-wrap items-center gap-2 p-3">
        <select aria-label="来源" className={selectStyle} value={filters.source ?? ""} onChange={(event) => filter({ source: (event.target.value as TraceSource) || undefined })}>
          <option value="">全部来源</option>
          {Object.entries(sources).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
        <select aria-label="状态" className={selectStyle} value={filters.status ?? ""} onChange={(event) => filter({ status: (event.target.value as TraceStatus) || undefined })}>
          <option value="">全部状态</option>
          {Object.entries(statuses).map(([key, [label]]) => <option key={key} value={key}>{label}</option>)}
        </select>
        <label className="sr-only" htmlFor="trace-model">模型</label>
        <select id="trace-model" className={cn(selectStyle, "max-w-56")} value={filters.model ?? ""} onChange={(event) => filter({ model: event.target.value || undefined })}>
          <option value="">全部模型</option>
          {[...new Set([...Object.keys(summary?.by_model ?? {}), ...(filters.model ? [filters.model] : [])])].sort().map((model) => <option key={model}>{model}</option>)}
        </select>
        <select aria-label="时间范围" className={selectStyle} value={days} onChange={(event) => filter({ days: Number(event.target.value) })}>
          {[1, 7, 30, 90].map((value) => <option key={value} value={value}>最近 {value} 天</option>)}
        </select>
        <label className="flex items-center gap-1.5 px-1 text-sm text-slate-600">
          <input type="checkbox" checked={!!filters.has_error} onChange={(event) => filter({ has_error: event.target.checked || undefined })} />仅看报错
        </label>
        <label className="flex items-center gap-1.5 px-1 text-sm text-slate-600">
          <input type="checkbox" checked={!!filters.has_fallback} onChange={(event) => filter({ has_fallback: event.target.checked || undefined })} />仅看 Fallback
        </label>
        <label className="flex items-center gap-1.5 px-1 text-sm text-slate-600">
          <input type="checkbox" checked={!!filters.has_red_alert} onChange={(event) => filter({ has_red_alert: event.target.checked || undefined })} />仅看 RED 告警
        </label>
        <select aria-label="用户反馈" className={selectStyle} value={filters.feedback ?? ""}
          onChange={(event) => filter({ feedback: (event.target.value as FeedbackRating) || undefined })}>
          <option value="">全部反馈</option><option value="thumbs_up">点赞</option><option value="thumbs_down">点踩</option>
        </select>
        <form className="flex items-center gap-1" onSubmit={(event) => {
          event.preventDefault();
          filter({ prompt_version: promptVersion.trim() || undefined });
        }}>
          <Input aria-label="Prompt 版本" placeholder="Prompt 版本（planner:2）" className="h-9 w-48 text-sm" value={promptVersion}
            onChange={(event) => setPromptVersion(event.target.value)} />
          <Button size="sm" type="submit" variant="outline">筛选</Button>
          {(promptVersion || filters.prompt_version) && <Button variant="ghost" size="icon" aria-label="清除 Prompt 版本"
            onClick={() => { setPromptVersion(""); filter({ prompt_version: undefined }); }}><X className="size-4" /></Button>}
        </form>
        <form className="flex min-w-52 flex-1 items-center gap-1" onSubmit={(event) => { event.preventDefault(); filter({ search: query.trim() }); }}>
          <Input aria-label="搜索 Trace" placeholder="Trace ID / 提问 / 回复" type="search" value={query} onChange={(event) => { setQuery(event.target.value); if (!event.target.value) filter({ search: undefined }); }} />
          <Button type="submit" variant="ghost" size="icon" aria-label="搜索"><Search className="size-4" /></Button>
        </form>
        <Button variant="outline" size="sm" onClick={() => setRevision((current) => current + 1)}><RefreshCw className="size-4" />刷新</Button>
      </Card>
      <div className="grid min-w-0 items-start gap-5 lg:grid-cols-[minmax(260px,0.72fr)_minmax(0,1.28fr)]">
        <Card className="min-w-0 overflow-hidden">
          <header className="flex items-center justify-between border-b border-slate-100 px-4 py-3">
            <h3 className="text-sm font-semibold text-slate-900">Trace 列表</h3>
            {list && <Badge>{integer.format(list.total)} 条</Badge>}
          </header>
          {listError && <p role="alert" className="p-4 text-sm text-rose-700">{listError}</p>}
          {!list && !listError && <p role="status" className="p-4 text-sm text-slate-500">正在加载 Trace…</p>}
          {list?.items.length === 0 && <p className="p-6 text-center text-sm text-slate-500">没有符合筛选条件的 Trace</p>}
          <div className="max-h-[70vh] divide-y divide-slate-100 overflow-auto">
            {list?.items.map((trace) => <button key={trace.trace_id} type="button" aria-pressed={trace.trace_id === selectedTraceId}
              className={cn("block w-full space-y-1.5 px-4 py-3 text-left hover:bg-slate-50", trace.trace_id === selectedTraceId && "bg-indigo-50")}
              onClick={() => onSelectTrace(trace.trace_id)}>
              <span className="flex flex-wrap gap-1.5">
                <TraceBadges trace={trace} />
                {trace.fallback_count > 0 && <Badge variant="warning">Fallback {trace.fallback_count}</Badge>}
                {trace.guard_flag_count > 0 && <Badge variant="warning">Guard {trace.guard_flag_count}</Badge>}
                {promptVersionPairs(trace.prompt_versions_json).map(([name, version]) => <Badge key={name} className="font-mono">{formatPromptVersionTag(name, version)}</Badge>)}
              </span>
              <span className="block truncate text-sm font-medium text-slate-800">{trace.input_preview || trace.output_preview || trace.name}</span>
              <span className="block truncate text-xs text-slate-500">{[trace.username, trace.user_role, timestamp.format(new Date(trace.created_at))].filter(Boolean).join(" · ")}</span>
              <span className="block text-xs text-slate-500">{milliseconds(trace.total_latency_ms)} · {integer.format(trace.prompt_tokens + trace.completion_tokens)} tokens</span>
            </button>)}
          </div>
          {(offset > 0 || (list?.total ?? 0) > pageSize) && <div className="flex justify-end gap-2 border-t border-slate-100 px-4 py-2">
            <Button variant="ghost" size="icon" aria-label="上一页" disabled={offset === 0 || !list}
              onClick={() => setFilters({ ...filters, offset: offset - pageSize })}><ChevronLeft className="size-4" /></Button>
            <Button variant="ghost" size="icon" aria-label="下一页" disabled={!list || offset + pageSize >= list.total}
              onClick={() => setFilters({ ...filters, offset: offset + pageSize })}><ChevronRight className="size-4" /></Button>
          </div>}
        </Card>
        {detail?.trace_id === selectedTraceId ? <div className="min-w-0 space-y-2">
          {detailError && <p role="alert" className="rounded-lg bg-rose-50 p-3 text-sm text-rose-700">{detailError}</p>}
          <TraceDetail key={detail.trace_id} trace={detail} {...links} onScoresChanged={() => setRevision((current) => current + 1)} />
        </div> :
          <Card className="p-8 text-center text-sm text-slate-500">
            {detailError ? <p role="alert" className="text-rose-700">{detailError}</p> : selectedTraceId ? "正在加载 Trace 详情…" : "选择一条 Trace 查看详情"}
          </Card>}
      </div>
    </div>
  </section>;
}
