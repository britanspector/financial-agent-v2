import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { Bot, Database, FileCheck2, Send, ShieldCheck, Square, TriangleAlert, UserRound } from "lucide-react";
import { AgentTimeline } from "@/components/AgentTimeline";
import { MessageContent } from "@/components/MessageContent";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/useChatStore";

const scenarios = [
  {
    title: "7-Tool 两融与适当性综合复核",
    tag: "全量复核",
    prompt: "请对客户 syn-user-0001 开展完整的两融与适当性综合复核。依次核验客户画像、两融账户、持仓、组合分析，并检索监管规则、业务规则与研究报告，共使用 7 个工具形成带 [E#] 引用的风险结论与处置建议。",
    icon: FileCheck2,
  },
  {
    title: "越权策略拦截与优雅降级",
    tag: "RBAC 验证",
    prompt: "请查询客户 syn-user-0050 的两融风险与维持担保比例，并结合公开监管知识说明预警线规则。若私有客户数据无权访问，请明确说明被策略拦截，并优雅降级为仅基于公开规则的回答。",
    icon: ShieldCheck,
  },
  {
    title: "混合检索 + 重排合规问答",
    tag: "RAG 检索",
    prompt: "维持担保比例低于预警线的监管规则与处置流程是什么？请使用混合检索与重排，给出清晰步骤并逐项引用证据。",
    icon: Database,
  },
] as const;

export function ChatPanel() {
  const { messages, isStreaming, streamingAnswer, liveNodes, sendMessage, stopStreaming, error } = useChatStore();
  const [draft, setDraft] = useState("");
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [messages, streamingAnswer, liveNodes.length]);

  function send(text = draft) {
    if (!text.trim() || isStreaming) return;
    setDraft("");
    void sendMessage(text);
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send();
    }
  }

  return (
    <section className="flex min-w-0 flex-1 flex-col bg-white">
      <div className="min-h-0 flex-1 overflow-y-auto">
        {messages.length === 0 && !isStreaming ? (
          <div className="mx-auto flex min-h-full max-w-4xl flex-col justify-center px-6 py-12">
            <div className="mb-8 text-center">
              <span className="mx-auto mb-4 flex size-12 items-center justify-center rounded-2xl bg-teal-50 text-teal-700"><Bot className="size-6" /></span>
              <h2 className="text-2xl font-semibold tracking-tight text-slate-900">今天要复核什么业务？</h2>
              <p className="mt-2 text-sm text-slate-500">选择预设场景，或在下方直接描述客户与分析目标。</p>
            </div>
            <div className="grid gap-3 lg:grid-cols-3">
              {scenarios.map(({ title, tag, prompt, icon: Icon }) => (
                <button key={title} type="button" onClick={() => send(prompt)} className="group rounded-xl border border-slate-200 bg-white p-4 text-left shadow-sm transition hover:-translate-y-0.5 hover:border-teal-300 hover:shadow-md">
                  <div className="mb-4 flex items-center justify-between"><span className="flex size-9 items-center justify-center rounded-lg bg-slate-100 text-slate-600 group-hover:bg-teal-50 group-hover:text-teal-700"><Icon className="size-4.5" /></span><Badge variant="info">{tag}</Badge></div>
                  <h3 className="text-sm font-semibold leading-6 text-slate-800">{title}</h3>
                  <p className="mt-2 line-clamp-3 text-xs leading-5 text-slate-500">{prompt}</p>
                </button>
              ))}
            </div>
          </div>
        ) : (
          <div className="mx-auto max-w-4xl space-y-6 px-5 py-7 sm:px-8">
            {messages.map((message) => {
              const assistant = message.role === "assistant";
              const metadata = message.metadata_json;
              const evidenceCount = Object.keys(metadata.evidence ?? {}).length;
              const usage = metadata.usage;
              const flags = metadata.guard_flags ?? [];
              return <article key={message.id} className={cn("flex gap-3", !assistant && "justify-end")}>
                {assistant && <span className="mt-1 flex size-8 shrink-0 items-center justify-center rounded-lg bg-teal-700 text-white"><Bot className="size-4" /></span>}
                <div className={cn("min-w-0", assistant ? "w-[calc(100%-2.75rem)]" : "max-w-[82%]")}>
                  <div className={cn("rounded-2xl", assistant ? "border border-slate-200 bg-white px-5 py-4 shadow-sm" : "bg-slate-800 px-4 py-3 text-white")}>
                    {assistant ? <MessageContent content={message.content} messageId={message.id} /> : <p className="whitespace-pre-wrap text-sm leading-6">{message.content}</p>}
                  </div>
                  {assistant && metadata.trace && metadata.trace.length > 0 && <div className="mt-2"><AgentTimeline nodes={metadata.trace} defaultOpen={false} /></div>}
                  {assistant && <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-slate-500">
                    {usage && <Badge>Prompt {usage.prompt_tokens ?? 0} / Completion {usage.completion_tokens ?? 0} / Cached {usage.cached_tokens ?? 0} · {usage.latency_ms ?? 0} ms</Badge>}
                    <button type="button" onClick={() => useChatStore.getState().inspectMessage(message.id, "evidence")} className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-white px-2 py-0.5 font-medium text-slate-600 hover:border-teal-300 hover:text-teal-700"><Database className="size-3" />证据来源 ({evidenceCount})</button>
                    <Badge variant={flags.length ? "warning" : "success"}>{flags.length ? <><TriangleAlert className="mr-1 size-3" />{flags.map((flag) => flag.type).join("、")}</> : <><ShieldCheck className="mr-1 size-3" />合规护栏通过</>}</Badge>
                  </div>}
                </div>
                {!assistant && <span className="mt-1 flex size-8 shrink-0 items-center justify-center rounded-lg bg-slate-200 text-slate-600"><UserRound className="size-4" /></span>}
              </article>;
            })}

            {isStreaming && <article className="flex gap-3">
              <span className="mt-1 flex size-8 shrink-0 items-center justify-center rounded-lg bg-teal-700 text-white"><Bot className="size-4 animate-soft-pulse" /></span>
              <div className="min-w-0 flex-1 space-y-3">
                <AgentTimeline nodes={liveNodes} />
                {streamingAnswer && <div className="rounded-2xl border border-slate-200 px-5 py-4 shadow-sm"><MessageContent content={streamingAnswer} /></div>}
              </div>
            </article>}
            {error && <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700"><TriangleAlert className="mr-2 inline size-4" />{error}</div>}
            <div ref={bottomRef} />
          </div>
        )}
      </div>

      <div className="border-t border-slate-200 bg-white px-4 py-3 sm:px-6">
        <div className="mx-auto flex max-w-4xl items-end gap-2 rounded-xl border border-slate-200 bg-white p-2 shadow-sm focus-within:border-teal-500 focus-within:ring-2 focus-within:ring-teal-100">
          <textarea value={draft} onChange={(event) => setDraft(event.target.value)} onKeyDown={onKeyDown} disabled={isStreaming} rows={2} placeholder="输入客户、业务问题或合规复核目标…" className="max-h-36 min-h-12 flex-1 resize-none border-0 bg-transparent px-2 py-1.5 text-base leading-6 text-slate-800 outline-none placeholder:text-slate-400 disabled:opacity-60" />
          {isStreaming ? <Button variant="danger" size="icon" aria-label="停止生成" onClick={stopStreaming}><Square className="size-4 fill-current" /></Button> : <Button size="icon" aria-label="发送消息" disabled={!draft.trim()} onClick={() => send()}><Send className="size-4" /></Button>}
        </div>
        <p className="mx-auto mt-1.5 max-w-4xl text-center text-xs text-slate-400">Enter 发送 · Shift+Enter 换行 · 业务结论请结合人工复核</p>
      </div>
    </section>
  );
}
