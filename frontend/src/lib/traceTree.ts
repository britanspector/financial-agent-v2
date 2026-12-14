import type { AgentObservationOut, JsonValue } from "@/types/api";

export interface TraceTreeNode {
  observation: AgentObservationOut;
  children: TraceTreeNode[];
}

export interface WaterfallRow {
  observation: AgentObservationOut;
  depth: number;
  startPct: number;
  widthPct: number;
  fallbackBadge: string | null;
}

export function buildTraceTree(observations: readonly AgentObservationOut[]): TraceTreeNode[] {
  const ordered = [...observations].sort((a, b) => a.sequence - b.sequence || a.id - b.id);
  const ids = new Set(ordered.map((item) => item.observation_id));
  const children = new Map<string, AgentObservationOut[]>();
  const roots: AgentObservationOut[] = [];
  for (const observation of ordered) {
    const parent = observation.parent_observation_id;
    if (parent && parent !== observation.observation_id && ids.has(parent)) {
      const siblings = children.get(parent) ?? [];
      siblings.push(observation);
      children.set(parent, siblings);
    } else {
      roots.push(observation);
    }
  }

  const tree: TraceTreeNode[] = [];
  const visited = new Set<string>();
  // Start with valid roots, then render any disconnected cycles as their own branches.
  for (const root of [...roots, ...ordered]) {
    const pending = [{ observation: root, siblings: tree }];
    while (pending.length) {
      const { observation, siblings } = pending.pop()!;
      if (visited.has(observation.observation_id)) continue;
      visited.add(observation.observation_id);
      const node: TraceTreeNode = { observation, children: [] };
      siblings.push(node);
      const descendants = children.get(observation.observation_id) ?? [];
      for (let index = descendants.length - 1; index >= 0; index--) {
        pending.push({ observation: descendants[index], siblings: node.children });
      }
    }
  }
  return tree;
}

function nonnegative(value: number): number {
  return Number.isFinite(value) ? Math.max(value, 0) : 0;
}

export function waterfallRows(observations: readonly AgentObservationOut[], traceDurationMs: number): WaterfallRow[] {
  const extent = observations.reduce(
    (end, item) => Math.max(end, nonnegative(item.start_offset_ms) + nonnegative(item.duration_ms)),
    Math.max(1, nonnegative(traceDurationMs)),
  );
  const pending = buildTraceTree(observations).reverse().map((node) => ({ node, depth: 0 }));
  const rows: WaterfallRow[] = [];
  while (pending.length) {
    const { node, depth } = pending.pop()!;
    const observation = node.observation;
    rows.push({
      observation,
      depth,
      startPct: nonnegative(observation.start_offset_ms) / extent * 100,
      widthPct: nonnegative(observation.duration_ms) / extent * 100,
      fallbackBadge: observation.is_fallback ? "Fallback" : null,
    });
    for (let index = node.children.length - 1; index >= 0; index--) {
      pending.push({ node: node.children[index], depth: depth + 1 });
    }
  }
  return rows;
}

export function formatTraceJson(value: unknown): string {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2) ?? "";
  } catch {
    return "[无法显示 JSON]";
  }
}

export function asTraceRecord(value: JsonValue): Record<string, JsonValue> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value : null;
}

export function promptMessages(input: JsonValue): { role: string; content: string }[] {
  const messages = asTraceRecord(input)?.messages;
  if (!Array.isArray(messages)) return [];
  return messages.map((message) => {
    const fields = asTraceRecord(message);
    return {
      role: typeof fields?.role === "string" ? fields.role : "message",
      content: formatTraceJson(fields?.content ?? message),
    };
  });
}
