import { useEffect, useRef, useState, type FormEvent } from "react";
import { Copy, LoaderCircle, Play, Plus, RotateCcw, Trash2 } from "lucide-react";
import { getPlaygroundModels, runPlayground } from "@/api/client";
import { ModalDialog } from "@/components/ModalDialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { formatSignedDelta, initialPlaygroundDraft, type PlaygroundResult } from "@/lib/playgroundHelpers";
import { formatTraceJson } from "@/lib/traceTree";
import type { AgentObservationOut, PlaygroundMessage, PlaygroundRunOut, PlaygroundRunRequest } from "@/types/api";

const selectStyle = "h-10 rounded-lg border border-slate-200 bg-white px-2 text-sm focus-visible:outline-indigo-500";
const blockStyle = "max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-slate-50 p-3 text-xs leading-5";
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 });
const roles: PlaygroundMessage["role"][] = ["system", "user", "assistant"];

function Delta({ next, baseline, unit }: { next: number; baseline: number; unit: string }) {
  const { text, tone } = formatSignedDelta(next, baseline, unit);
  return <Badge variant={tone === "better" ? "success" : tone === "worse" ? "warning" : "default"}>{text}</Badge>;
}

function GenerationResult({ result, baseline }: { result: PlaygroundResult; baseline?: PlaygroundResult }) {
  const [copyStatus, setCopyStatus] = useState("");
  const metrics = [
    { label: "耗时", field: "latency_ms", unit: "ms" },
    { label: "Prompt", field: "prompt_tokens", unit: "tokens" },
    { label: "Completion", field: "completion_tokens", unit: "tokens" },
    { label: "Cached", field: "cached_tokens", unit: "tokens" },
  ] as const;

  async function copy() {
    try {
      await navigator.clipboard.writeText(result.raw_output);
      setCopyStatus("已复制");
    } catch {
      setCopyStatus("复制失败");
    }
  }

  return <Card className="min-w-0 space-y-3 p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="text-sm font-semibold">{baseline ? "Playground 新结果" : "原始执行（Baseline）"}</h3>
      {baseline && <Button variant="outline" size="sm" onClick={() => void copy()}>
        <Copy className="size-3.5" /><span aria-live="polite">{copyStatus || "复制输出"}</span>
      </Button>}
    </div>
    <p className="break-all font-mono text-sm text-indigo-700">{result.model_used || "—"}</p>
    <dl className="grid grid-cols-2 gap-2 text-sm">
      {metrics.map(({ label, field, unit }) => <div key={field} className="space-y-1 rounded-lg bg-slate-50 p-2">
        <dt className="text-xs text-slate-500">{label}</dt>
        <dd className="flex flex-wrap items-center gap-1.5">
          <span>{result[field].toLocaleString()} {unit}</span>
          {baseline && <Delta next={result[field]} baseline={baseline[field]} unit={unit} />}
        </dd>
      </div>)}
      <div className="rounded-lg bg-slate-50 p-2"><dt className="text-xs text-slate-500">Cache 命中率</dt>
        <dd>{percent.format(result.cache_hit_rate)}</dd>
      </div>
    </dl>
    {result.parse_error && <p role="alert" className="break-words rounded-lg bg-amber-50 p-3 text-sm text-amber-900">
      JSON 解析失败 · {result.parse_error}
    </p>}
    <div className="space-y-1"><h4 className="text-xs font-medium text-slate-600">原始输出</h4>
      <pre className={blockStyle}>{result.raw_output || "—"}</pre>
    </div>
    {result.parsed_json !== null && <details className="space-y-2">
      <summary className="cursor-pointer text-sm font-medium text-indigo-700">解析后的 JSON</summary>
      <pre className={blockStyle}>{formatTraceJson(result.parsed_json)}</pre>
    </details>}
  </Card>;
}

function editableMessages(messages: PlaygroundMessage[]) {
  return messages.map((message, id) => ({ ...message, id }));
}

export function TracePlaygroundModal({ observation, onClose }: { observation: AgentObservationOut; onClose: () => void }) {
  const [initial] = useState(() => initialPlaygroundDraft(observation));
  const [messages, setMessages] = useState(() => editableMessages(initial.messages));
  const nextId = useRef(initial.messages.length);
  const [model, setModel] = useState(initial.model);
  const [models, setModels] = useState<string[]>([]);
  const [defaultModel, setDefaultModel] = useState("");
  const [customModel, setCustomModel] = useState(false);
  const [temperature, setTemperature] = useState(String(initial.temperature));
  const [format, setFormat] = useState<NonNullable<PlaygroundRunRequest["response_format_mode"]>>(initial.responseFormatMode);
  const [allowFallback, setAllowFallback] = useState(false);
  const [history, setHistory] = useState<PlaygroundRunOut[]>([]);
  const [activeRun, setActiveRun] = useState(0);
  const [error, setError] = useState("");
  const [modelError, setModelError] = useState("");
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  const selectedModel = model || (!customModel ? defaultModel : "");
  const modelOptions = [...new Set([initial.model, ...models].filter(Boolean))];
  const result = history[activeRun];

  useEffect(() => {
    const controller = new AbortController();
    void getPlaygroundModels(controller.signal).then((data) => {
      setDefaultModel(data.default_model);
      setModels(data.models);
    }, (err: Error) => { if (!controller.signal.aborted) setModelError(err.message); });
    return () => { controller.abort(); request.current?.abort(); };
  }, []);

  function restore() {
    setMessages(editableMessages(initial.messages));
    setModel(initial.model);
    setCustomModel(false);
    setTemperature(String(initial.temperature));
    setFormat(initial.responseFormatMode);
    setAllowFallback(false);
  }

  function updateMessage(id: number, changes: Partial<PlaygroundMessage>) {
    setMessages((previous) => previous.map((message) => message.id === id ? { ...message, ...changes } : message));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedModel.trim() || !messages.length || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    try {
      const run = await runPlayground({
        source_trace_id: observation.trace_id,
        source_observation_id: observation.observation_id,
        messages: messages.map(({ role, content }) => ({ role, content })),
        model: selectedModel.trim(),
        temperature: Number(temperature),
        response_format_mode: format,
        allow_fallback: allowFallback,
      }, controller.signal);
      if (controller.signal.aborted) return;
      setHistory((previous) => [...previous, run]);
      setActiveRun(history.length);
    } catch (err) {
      if (!controller.signal.aborted) setError((err as Error).message);
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <ModalDialog title="生成 Playground" subtitle={[observation.name, observation.stage].filter(Boolean).join(" · ")}
    onClose={onClose} className="max-w-6xl">
    <div className="space-y-5 p-5">
      <form className="space-y-3" onSubmit={(event) => void submit(event)}>
        <div className="flex flex-wrap items-end gap-3">
          <label className="grid min-w-52 flex-1 gap-1 text-xs font-medium text-slate-600">模型
            <select className={selectStyle} value={customModel ? "" : selectedModel} onChange={(event) => {
              setCustomModel(!event.target.value);
              setModel(event.target.value);
            }}>
              {modelOptions.map((name) => <option key={name} value={name}>{name}</option>)}
              <option value="">自定义模型</option>
            </select>
          </label>
          {(customModel || !selectedModel) && <label className="grid min-w-52 flex-1 gap-1 text-xs font-medium text-slate-600">模型名称
            <Input required maxLength={120} value={model} onChange={(event) => { setCustomModel(true); setModel(event.target.value); }} />
          </label>}
          <label className="grid w-28 gap-1 text-xs font-medium text-slate-600">Temperature
            <Input type="number" required min={0} max={2} step="any" value={temperature} onChange={(event) => setTemperature(event.target.value)} />
          </label>
          <label className="grid gap-1 text-xs font-medium text-slate-600">响应格式
            <select className={selectStyle} value={format} onChange={(event) => setFormat(event.target.value as typeof format)}>
              <option value="text">text</option><option value="json_object">json_object</option>
            </select>
          </label>
          <label className="flex h-10 items-center gap-2 text-sm text-slate-600">
            <input type="checkbox" checked={allowFallback} onChange={(event) => setAllowFallback(event.target.checked)} />允许 Fallback
          </label>
          <Button variant="outline" onClick={restore}><RotateCcw className="size-4" />恢复原始输入</Button>
          <Button type="submit" disabled={busy || !messages.length || !selectedModel.trim()} className="bg-indigo-700 hover:bg-indigo-800">
            {busy ? <LoaderCircle className="size-4 animate-spin" /> : <Play className="size-4" />}{busy ? "运行中…" : "运行对比"}
          </Button>
        </div>
        {modelError && <p role="status" className="text-sm text-amber-800">加载模型列表失败 · {modelError}</p>}
        <div className="max-h-80 space-y-2 overflow-y-auto">
          {messages.map(({ id, role, content }, index) => <div key={id} className="flex items-start gap-2 rounded-lg border border-slate-200 p-2">
            <select aria-label={`消息 ${index + 1} 角色`} className={selectStyle} value={role}
              onChange={(event) => updateMessage(id, { role: event.target.value as PlaygroundMessage["role"] })}>
              {roles.map((value) => <option key={value}>{value}</option>)}
            </select>
            <textarea aria-label={`消息 ${index + 1} 内容`} rows={3}
              className="min-w-0 flex-1 rounded-lg border border-slate-200 p-2 font-mono text-xs leading-5"
              value={content} onChange={(event) => updateMessage(id, { content: event.target.value })} />
            <Button variant="ghost" size="icon" aria-label={`删除消息 ${index + 1}`}
              onClick={() => setMessages((previous) => previous.filter((message) => message.id !== id))}>
              <Trash2 className="size-4" />
            </Button>
          </div>)}
        </div>
        <Button size="sm" variant="outline" onClick={() => {
          const id = nextId.current++;
          setMessages((previous) => [...previous, { id, role: "user", content: "" }]);
        }}><Plus className="size-4" />添加消息</Button>
      </form>
      {error && <p role="alert" className="rounded-lg bg-rose-50 p-3 text-sm text-rose-800">{error}</p>}
      {history.length > 1 && <label className="flex flex-wrap items-center gap-2 text-sm text-slate-600">本次会话的运行记录
        <select className={selectStyle} value={activeRun} onChange={(event) => setActiveRun(Number(event.target.value))}>
          {history.map((run, index) => <option key={index} value={index}>
            #{index + 1} · {new Date(run.executed_at).toLocaleTimeString()} · {run.model_used}
          </option>)}
        </select>
      </label>}
      <div className="grid gap-4 md:grid-cols-2">
        <GenerationResult result={initial.baseline} />
        {result ? <GenerationResult key={activeRun} result={result} baseline={initial.baseline} /> :
          <Card className="space-y-3 border-dashed p-4">
            <h3 className="text-sm font-semibold">Playground 新结果</h3>
            <p role="status" className="text-sm text-slate-500">{busy ? "等待模型响应…" : "运行对比后显示结果。"}</p>
          </Card>}
      </div>
    </div>
  </ModalDialog>;
}
