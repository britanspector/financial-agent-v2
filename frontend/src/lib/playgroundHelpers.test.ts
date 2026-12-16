import { describe, expect, it } from "vitest";
import { formatSignedDelta, initialPlaygroundDraft, parseCommaList, parseLinesList } from "@/lib/playgroundHelpers";
import type { AgentObservationOut } from "@/types/api";

const observation: AgentObservationOut = {
  id: 1, observation_id: "generation", trace_id: "trace", parent_observation_id: null,
  obs_type: "generation", name: "chat_json", stage: "planner", level: "DEFAULT", status: "fallback",
  sequence: 2, start_offset_ms: 10, duration_ms: 150, model: "fallback", requested_model: "original",
  is_fallback: true, attempt_index: 2, prompt_tokens: 20, completion_tokens: 5, cached_tokens: 8,
  input_json: {
    model: "fallback", temperature: 0.4, response_format: { type: "json_object" },
    messages: [{ role: "system", content: "context" }, { role: "user", content: "保留空格 " }, { role: "assistant", content: "" }],
  },
  output_json: { raw: " {\"decision\":\"no_tool\"} ", parsed: { decision: "no_tool" } },
  metadata_json: {}, error_message: null, started_at: "2026-12-16T00:00:00Z", ended_at: null,
};

describe("Playground draft", () => {
  it("restores the captured roles, prompts, settings, and actual baseline metrics", () => {
    expect(initialPlaygroundDraft(observation)).toEqual({
      messages: [{ role: "system", content: "context" }, { role: "user", content: "保留空格 " }, { role: "assistant", content: "" }],
      model: "fallback", temperature: 0.4, responseFormatMode: "json_object",
      baseline: {
        model_used: "fallback", raw_output: " {\"decision\":\"no_tool\"} ", parsed_json: { decision: "no_tool" },
        parse_error: null, latency_ms: 150, prompt_tokens: 20, completion_tokens: 5, cached_tokens: 8, cache_hit_rate: 0.4,
      },
    });
  });

  it("uses text mode when inputs are absent or the format is unsupported", () => {
    const result = initialPlaygroundDraft({
      ...observation, input_json: null, model: null, prompt_tokens: 0, output_json: "raw result",
    });
    expect(result).toMatchObject({
      messages: [], model: "original", temperature: 0, responseFormatMode: "text",
      baseline: { model_used: "original", raw_output: "raw result", parsed_json: null, cache_hit_rate: 0 },
    });
    expect(initialPlaygroundDraft({
      ...observation, input_json: { response_format: { type: "text" }, messages: ["[truncated]"] },
    })).toMatchObject({ responseFormatMode: "text", messages: [] });
  });
});

describe("comparison and list helpers", () => {
  it.each([
    [220, 100, "ms", "+120 ms", "worse"],
    [50, 400, "tokens", "-350 tokens", "better"],
    [42, 42, "ms", "0 ms", "neutral"],
  ])("formats %s versus %s in %s", (next, prev, unit, text, tone) => {
    expect(formatSignedDelta(next, prev, unit)).toEqual({ text, tone });
  });

  it("trims line and comma lists, ignores blanks, and deduplicates tools in order", () => {
    expect(parseLinesList(" 第一条\r\n\r\n第二条 \n")).toEqual(["第一条", "第二条"]);
    expect(parseCommaList(" a, b，a,, c ")).toEqual(["a", "b", "c"]);
    expect(parseLinesList(" ")).toEqual([]);
    expect(parseCommaList("， ,")).toEqual([]);
  });
});
