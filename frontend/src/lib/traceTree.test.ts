import { describe, expect, it } from "vitest";
import { buildTraceTree, formatTraceJson, promptMessages, waterfallRows } from "@/lib/traceTree";
import type { AgentObservationOut } from "@/types/api";

function observation(id: number, parent: number | null, fields: Partial<AgentObservationOut> = {}): AgentObservationOut {
  return {
    id, observation_id: String(id), trace_id: "trace", parent_observation_id: parent === null ? null : String(parent),
    obs_type: "span", name: `span-${id}`, stage: null, level: "DEFAULT", status: "ok",
    sequence: id, start_offset_ms: 0, duration_ms: 0, model: null, requested_model: null, is_fallback: false,
    attempt_index: 0, prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0,
    input_json: null, output_json: null, metadata_json: {}, error_message: null,
    started_at: "2026-12-15T00:00:00Z", ended_at: null, ...fields,
  };
}

describe("trace waterfall", () => {
  it("groups interleaved parallel spans by parent and preserves sibling order", () => {
    const items = [observation(5, 2), observation(4, 3), observation(3, 1), observation(2, 1), observation(1, null)];
    const [root] = buildTraceTree(items);
    expect(root.children.map((node) => [node.observation.id, node.children[0].observation.id])).toEqual([[2, 5], [3, 4]]);
    expect(waterfallRows(items, 100).map(({ observation: item, depth }) => [item.id, depth]))
      .toEqual([[1, 0], [2, 1], [5, 2], [3, 1], [4, 2]]);
    expect(items.map((item) => item.id)).toEqual([5, 4, 3, 2, 1]);
  });

  it("scales bars against the full extent and labels fallback attempts", () => {
    const item = observation(1, null, { obs_type: "generation", start_offset_ms: 50, duration_ms: 150, is_fallback: true });
    expect(waterfallRows([item], 100)[0]).toMatchObject({ startPct: 25, widthPct: 75, fallbackBadge: "Fallback" });
    expect(waterfallRows([observation(2, null, { duration_ms: -5 })], 0)[0])
      .toMatchObject({ startPct: 0, widthPct: 0, fallbackBadge: null });
  });

  it("keeps orphaned and cyclic observations visible once", () => {
    const items = [observation(1, 2), observation(2, 1), observation(3, 99), observation(4, 4)];
    expect(waterfallRows(items, 0).map(({ observation: item }) => item.id)).toEqual([3, 4, 1, 2]);
    expect(waterfallRows([], 0)).toEqual([]);
  });
});

describe("trace payload formatting", () => {
  it("preserves message roles, text, and structured content", () => {
    expect(promptMessages({
      messages: [
        { role: "system", content: "<b>literal</b>" },
        { role: "user", content: [{ type: "text", text: "question" }] },
        { role: "assistant", content: "" },
      ],
    })).toEqual([
      { role: "system", content: "<b>literal</b>" },
      { role: "user", content: '[\n  {\n    "type": "text",\n    "text": "question"\n  }\n]' },
      { role: "assistant", content: "" },
    ]);
    expect(promptMessages(null)).toEqual([]);
    expect(promptMessages({ messages: ["[truncated]"] })).toEqual([{ role: "message", content: "[truncated]" }]);
  });

  it("handles malformed or circular data", () => {
    const circular: { self?: unknown } = {};
    circular.self = circular;
    expect(formatTraceJson(circular)).toBe("[无法显示 JSON]");
    expect(formatTraceJson(undefined)).toBe("");
  });
});
