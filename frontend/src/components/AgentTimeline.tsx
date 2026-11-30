import { useState } from "react";
import { Check, ChevronDown, ChevronRight, CircleAlert, LoaderCircle } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type { LiveNode } from "@/stores/useChatStore";
import type { TraceNode } from "@/types/api";

const labels: Record<string, string> = {
  load_context: "加载上下文",
  planner: "结构化规划",
  validator: "权限与规范校验",
  executor: "并行工具与 RAG 子图",
  evidence_gate: "前置证据门控",
  writer: "流式报告生成",
  post_guard: "合规红线护栏",
};

function summaries(node: TraceNode) {
  const keys = ["decision", "route", "ready_count", "blocked", "failed", "success", "evidence_count", "chars", "guard_flags"] as const;
  const items = keys.flatMap((key) => node[key] === undefined ? [] : [`${key}: ${String(node[key])}`]);
  if (node.tools?.length) items.push(`tools: ${node.tools.join(", ")}`);
  if (node.blocked_tools?.length) items.push(`blocked: ${node.blocked_tools.join(", ")}`);
  return items;
}

export function AgentTimeline({ nodes, defaultOpen = true }: { nodes: Array<TraceNode | LiveNode>; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  if (nodes.length === 0) return null;
  return (
    <div className="rounded-xl border border-slate-200 bg-slate-50/70">
      <button type="button" onClick={() => setOpen(!open)} className="flex w-full items-center justify-between px-4 py-3 text-sm font-semibold text-slate-700">
        <span className="flex items-center gap-2">{open ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}Agent 执行时间轴</span>
        <span className="text-xs font-normal text-slate-400">{nodes.length} 个步骤</span>
      </button>
      {open && <div className="border-t border-slate-200 px-4 py-3">
        {nodes.map((node, index) => {
          const status = "status" in node ? node.status : node.error ? "error" : "done";
          return <div key={`${node.node}-${index}`} className="relative flex gap-3 pb-4 last:pb-0">
            {index < nodes.length - 1 && <span className="absolute left-[9px] top-5 h-full w-px bg-slate-200" />}
            <span className={`relative z-10 mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full ${status === "running" ? "bg-teal-100 text-teal-700" : status === "error" ? "bg-rose-100 text-rose-700" : "bg-emerald-100 text-emerald-700"}`}>
              {status === "running" ? <LoaderCircle className="size-3.5 animate-spin" /> : status === "error" ? <CircleAlert className="size-3" /> : <Check className="size-3" />}
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2"><span className="text-sm font-medium text-slate-700">{labels[node.node] ?? node.node}</span>{node.duration_ms !== undefined && <span className="font-mono text-xs text-slate-400">{node.duration_ms} ms</span>}</div>
              {summaries(node).length > 0 && <div className="mt-1.5 flex flex-wrap gap-1">{summaries(node).map((item) => <Badge key={item}>{item}</Badge>)}</div>}
              {node.error && <p className="mt-1 text-xs text-rose-600">{node.error}</p>}
            </div>
          </div>;
        })}
      </div>}
    </div>
  );
}
