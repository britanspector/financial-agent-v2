import { describe, expect, it } from "vitest";
import { formatPromptVersionTag, lineDiffSummary, promptFamilyLabel, promptLabelMeta, promptVersionPairs, summarizeTraceScores } from "@/lib/governanceHelpers";
import type { TraceScoreOut } from "@/types/api";

function score(id: number, overrides: Partial<TraceScoreOut> = {}): TraceScoreOut {
  return {
    id, trace_id: "trace-1", observation_id: null, message_id: null,
    name: "review", source: "admin", value: null, string_value: null, comment: "",
    metadata_json: {}, created_by_user_id: null, created_by_username: null,
    created_at: "2026-12-15T10:00:00Z", ...overrides,
  };
}

describe("prompt version labels", () => {
  it("formats and sorts snapshots and accepts missing data", () => {
    expect(formatPromptVersionTag("planner", 2)).toBe("planner:v2");
    expect(promptVersionPairs({ writer: 1, planner: 2 })).toEqual([["planner", 2], ["writer", 1]]);
    expect(promptVersionPairs()).toEqual([]);
  });

  it("maps all labels and falls back to the raw family name", () => {
    expect(promptLabelMeta("production")).toEqual({ label: "线上生效", variant: "success" });
    expect(promptLabelMeta("staging")).toEqual({ label: "预发布", variant: "info" });
    expect(promptLabelMeta("draft")).toEqual({ label: "草稿", variant: "default" });
    expect(promptLabelMeta("archived")).toEqual({ label: "已归档", variant: "default" });
    expect(promptFamilyLabel("request_scope")).toBe("请求范围判定");
    expect(promptFamilyLabel("custom")).toBe("custom");
  });
});

describe("summarizeTraceScores", () => {
  it("identifies the newest governance scores regardless of input order and keeps custom scores", () => {
    const fail = score(3, { source: "online_eval", name: "online_red_check", string_value: "RED_FAIL" });
    const pass = { ...fail, id: 2, string_value: "PASS" };
    const up = score(5, { source: "user", name: "user_feedback", string_value: "thumbs_up" });
    const down = { ...up, id: 4, string_value: "thumbs_down", created_at: "2026-12-16T10:00:00Z" };
    const custom = score(1, { name: "online_red_check" });

    expect(summarizeTraceScores([custom, fail, up, down, pass])).toEqual({
      latestFeedback: down, latestRedCheck: fail, hasRedAlert: true, otherScores: [custom],
    });
    expect(summarizeTraceScores([fail, { ...pass, id: 6 }]).hasRedAlert).toBe(false);
    expect(summarizeTraceScores([])).toEqual({
      latestFeedback: undefined, latestRedCheck: undefined, hasRedAlert: false, otherScores: [],
    });
  });
});

describe("lineDiffSummary", () => {
  it("handles identical content, empty versions, and line endings", () => {
    expect(lineDiffSummary("one\r\ntwo", "one\ntwo")).toEqual({ added: 0, removed: 0, changed: 0 });
    expect(lineDiffSummary("", "one\ntwo")).toEqual({ added: 2, removed: 0, changed: 0 });
    expect(lineDiffSummary("one", "")).toEqual({ added: 0, removed: 1, changed: 0 });
  });

  it("pairs replacements within a hunk and preserves separated insertions and deletions", () => {
    expect(lineDiffSummary("a\nb\nc\nd\ne", "a\nx\nc\nd\nf\ne")).toEqual({ added: 1, removed: 0, changed: 1 });
    expect(lineDiffSummary("a\nb\nc\nd", "a\nc\nx\nd")).toEqual({ added: 1, removed: 1, changed: 0 });
  });
});
