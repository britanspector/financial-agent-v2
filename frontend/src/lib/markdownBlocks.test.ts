import { describe, expect, it, vi } from "vitest";
import { splitMarkdownBlocks } from "@/lib/markdownBlocks";
import { createFrameTokenBatcher } from "@/stores/useChatStore";

describe("splitMarkdownBlocks", () => {
  it("returns empty array for empty input", () => {
    expect(splitMarkdownBlocks("")).toEqual([]);
  });

  it("splits paragraphs, headings, and thematic breaks into stable blocks", () => {
    const md = [
      "## 风险摘要",
      "当前账户担保比例接近预警线。",
      "",
      "---",
      "建议补充保证金 [E1]。",
    ].join("\n");
    expect(splitMarkdownBlocks(md)).toEqual([
      "## 风险摘要",
      "当前账户担保比例接近预警线。",
      "---",
      "建议补充保证金 [E1]。",
    ]);
  });

  it("keeps GFM tables intact as a single block", () => {
    const md = [
      "持仓汇总如下：",
      "",
      "| 股票 | 市值 | 风险等级 |",
      "| --- | --- | --- |",
      "| 600519 | 500万 | 中 |",
      "| 000001 | 200万 | 低 |",
      "",
      "以上数据截至收盘。",
    ].join("\n");
    const blocks = splitMarkdownBlocks(md);
    expect(blocks).toHaveLength(3);
    expect(blocks[0]).toBe("持仓汇总如下：");
    expect(blocks[1]).toContain("| 600519 | 500万 | 中 |");
    expect(blocks[1]).toContain("| 000001 | 200万 | 低 |");
    expect(blocks[2]).toBe("以上数据截至收盘。");
  });

  it("preserves fenced code blocks containing blank lines", () => {
    const md = [
      "SQL 查询如下：",
      "",
      "```sql",
      "SELECT client_id",
      "",
      "FROM fin_margin_daily;",
      "```",
      "",
      "执行完成。",
    ].join("\n");
    const blocks = splitMarkdownBlocks(md);
    expect(blocks).toHaveLength(3);
    expect(blocks[1]).toBe("```sql\nSELECT client_id\n\nFROM fin_margin_daily;\n```");
  });

  it("keeps finished prefix blocks string-identical when appending streaming tokens", () => {
    const before = "第一段分析已经完成。\n\n第二段正在流";
    const after = `${before}式输出更多内容`;
    const blocksBefore = splitMarkdownBlocks(before);
    const blocksAfter = splitMarkdownBlocks(after);
    expect(blocksBefore).toHaveLength(2);
    expect(blocksAfter).toHaveLength(2);
    // React.memo compares block string equality: completed prefix block stays untouched.
    expect(blocksAfter[0]).toBe(blocksBefore[0]);
    expect(blocksAfter[1]).toBe("第二段正在流式输出更多内容");
  });
});

describe("createFrameTokenBatcher", () => {
  it("coalesces bursty token chunks into a single flush per frame", () => {
    vi.useFakeTimers();
    const flushes: string[] = [];
    const batcher = createFrameTokenBatcher((chunk) => flushes.push(chunk));

    for (let i = 0; i < 50; i += 1) {
      batcher.push(`t${i}-`);
    }
    expect(flushes).toHaveLength(0);

    vi.advanceTimersByTime(20);
    expect(flushes).toHaveLength(1);
    expect(flushes[0]).toContain("t0-t1-");
    expect(flushes[0]).toContain("t49-");

    batcher.push("tail");
    batcher.flushNow();
    expect(flushes).toEqual([flushes[0], "tail"]);
    vi.useRealTimers();
  });
});
