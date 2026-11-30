import { describe, expect, it } from "vitest";
import { citationsToMarkdown, extractCitationIds, splitCitations } from "@/lib/citations";

describe("citations", () => {
  it("splits inline citations without losing surrounding text", () => {
    expect(splitCitations("结论 [E1]，另见 [E20]。")) .toEqual([
      { type: "text", value: "结论 " },
      { type: "citation", value: "[E1]", evidenceId: "E1" },
      { type: "text", value: "，另见 " },
      { type: "citation", value: "[E20]", evidenceId: "E20" },
      { type: "text", value: "。" },
    ]);
  });

  it("extracts unique citation IDs in encounter order", () => {
    expect(extractCitationIds("[E2] [E1] [E2]")) .toEqual(["E2", "E1"]);
  });

  it("converts citations into local evidence links", () => {
    expect(citationsToMarkdown("规则见 [E3]")) .toBe("规则见 [E3](#evidence-E3)");
  });
});
