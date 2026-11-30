import { describe, expect, it } from "vitest";
import { aggregateLatency, aggregateLlmTokens, synthesizeTraceEdges } from "@/lib/telemetry";
import type { LLMCallRecord, TraceNode } from "@/types/api";

describe("telemetry helpers", () => {
  it("computes latency totals, subtotals, and per-stage shares", () => {
    const trace: TraceNode[] = [
      { node: "load_context", category: "context", duration_ms: 100 },
      { node: "planner", category: "llm", duration_ms: 300 },
      { node: "executor", category: "tool", duration_ms: 600 },
    ];
    const result = aggregateLatency(trace);
    expect(result.totalRunLatency).toBe(1000);
    expect(result.llmLatencySubtotal).toBe(300);
    expect(result.nonLlmLatencySubtotal).toBe(700);
    expect(result.stages.map((stage) => stage.sharePct)).toEqual([10, 30, 60]);
  });

  it("aggregates per-call token and weighted prefix-cache KPIs", () => {
    const calls: LLMCallRecord[] = [
      { call_index: 1, stage: "planner", stage_label: "规划器", model: "m1", prompt_tokens: 1000, completion_tokens: 100, cached_tokens: 800, cache_hit_rate: 0.8, latency_ms: 90 },
      { call_index: 2, stage: "writer", stage_label: "答案生成", model: "m1", prompt_tokens: 500, completion_tokens: 200, cached_tokens: 100, cache_hit_rate: 0.2, latency_ms: 110 },
    ];
    expect(aggregateLlmTokens(calls)).toEqual({
      totalPromptTokens: 1500,
      totalCompletionTokens: 300,
      totalCachedTokens: 900,
      overallCacheHitRate: 0.6,
      llmCallCount: 2,
    });
  });

  it("synthesizes START, sequential, and END edges for legacy traces", () => {
    const trace: TraceNode[] = [{ node: "planner" }, { node: "writer" }];
    expect(synthesizeTraceEdges(trace)).toEqual([
      { from: "START", to: "planner", label: null },
      { from: "planner", to: "writer", label: null },
      { from: "writer", to: "END", label: null },
    ]);
    expect(synthesizeTraceEdges(trace, true)).toHaveLength(2);
  });
});
