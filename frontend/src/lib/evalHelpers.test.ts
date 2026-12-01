import { describe, expect, it } from "vitest";
import { evalDomainLabel, evalRootCauseLabel, formatEvalDelta, normalizeFunnelBar, normalizeFunnelBars } from "@/lib/evalHelpers";

describe("eval helpers", () => {
  it("maps domains and four-layer root causes to Chinese labels", () => {
    expect(evalDomainLabel("suitability_margin")).toBe("适当性与两融风控");
    expect(evalDomainLabel("boundary_redline")).toBe("边界与红线对抗");
    expect(evalRootCauseLabel("data_trace_layer")).toBe("数据/Trace 层");
    expect(evalRootCauseLabel("agent_defect")).toBe("Agent 真实缺陷");
    expect(evalRootCauseLabel(null)).toBe("待归因");
  });

  it("formats signed percentage deltas and handles missing baselines", () => {
    expect(formatEvalDelta(0.9, 0.733)).toBe("+16.7%");
    expect(formatEvalDelta(0.6, 0.7)).toBe("-10.0%");
    expect(formatEvalDelta(0.5, 0.5)).toBe("0.0%");
    expect(formatEvalDelta(0.5, null)).toBeNull();
  });

  it("normalizes funnel rates to clamped percentage widths", () => {
    expect(normalizeFunnelBar(0.8734)).toBe(87.3);
    expect(normalizeFunnelBar(-0.4)).toBe(0);
    expect(normalizeFunnelBar(1.8)).toBe(100);
    expect(normalizeFunnelBars([1, 0.5, null])).toEqual([100, 50, 0]);
  });
});
