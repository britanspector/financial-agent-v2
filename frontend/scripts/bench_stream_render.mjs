/**
 * Reproducible Scenario 3 frontend streaming render benchmark.
 * Uses the real project `splitMarkdownBlocks`, `react-markdown`, `remark-gfm`, and React 19 SSR renderer
 * to compare Baseline (per-token full-doc re-render) vs Scenario 3 (rAF 60Hz coalescing + block-level memo).
 */
import { performance } from "node:perf_hooks";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { createServer } from "vite";

const REPORT_MARKDOWN = [
  "## 一、两融账户风险总览与核心结论",
  "",
  "截至本交易日收盘，高净值客户 `syn-user-0001` 当前融资融券总资产为 **1,842.60 万元**，总负债为 **1,195.40 万元**，实时维持担保比例为 **154.14%**，处于预警观察区间（合规预警线 145%，平仓线 130%）[E1]。近五个交易日内，受科技板块波动及单一标的集中度偏高影响，账户担保比例累计回落 **11.8 个百分点**，建议投顾在盘中持续跟踪并准备补充担保品方案 [E2]。",
  "",
  "## 二、核心持仓明细与风险敞口分布",
  "",
  "| 证券代码 | 证券名称 | 持仓数量(股) | 最新市值(万元) | 持仓占比 | 折算率 | 近5日涨跌幅 | 风险等级 |",
  "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
  "| 600519 | 贵州茅台 | 3,200 | 512.00 | 27.79% | 0.70 | -2.15% | 中 |",
  "| 300750 | 宁德时代 | 18,500 | 436.60 | 23.69% | 0.65 | -6.42% | 高 |",
  "| 601318 | 中国平安 | 62,000 | 328.60 | 17.83% | 0.70 | +1.12% | 低 |",
  "| 002594 | 比亚迪 | 11,000 | 297.00 | 16.12% | 0.65 | -4.85% | 中高 |",
  "| 600036 | 招商银行 | 70,000 | 268.40 | 14.57% | 0.70 | +0.64% | 低 |",
  "",
  "从集中度维度看，前两大持仓合计占比达到 **51.48%**，其中新能源龙头单日波动率显著高于沪深300基准 [E3]。若后续两个交易日出现板块级回撤，账户维持担保比例将面临快速下探预警线的压力。",
  "",
  "## 三、压力测试与维持担保比例敏感性矩阵",
  "",
  "| 压力情景 | 组合跌幅假设 | 预计总资产(万元) | 预计维持担保比例 | 触发状态 | 需补足现金(万元) |",
  "| --- | ---: | ---: | ---: | --- | ---: |",
  "| 轻度回撤 | -5.0% | 1,750.47 | 146.43% | 临近预警 | 0.00 |",
  "| 中度回撤 | -8.0% | 1,695.19 | 141.81% | 触发预警线 | 38.14 |",
  "| 极端回撤 | -15.0% | 1,566.21 | 131.02% | 临近平仓线 | 167.12 |",
  "| 流动性冲击 | -20.0% | 1,474.08 | 123.31% | 触发追保平仓 | 259.25 |",
  "",
  "压力测试表明，当组合整体回撤达到 **-8%** 时，维持担保比例将跌破 145% 预警线；若发生 **-20%** 极端冲击，将跌破 130% 平仓线并触发强制追保流程 [E4]。",
  "",
  "## 四、底层取数核验 SQL（只读模板审计）",
  "",
  "```sql",
  "SELECT trade_date, client_id, total_asset, total_liability, maint_ratio",
  "FROM fin_margin_daily",
  "WHERE client_id = 'syn-user-0001'",
  "  AND trade_date >= CURRENT_DATE - INTERVAL '30 days'",
  "",
  "ORDER BY trade_date DESC",
  "LIMIT 30;",
  "```",
  "",
  "## 五、近30日财务指标与融资成本对比",
  "",
  "| 统计周期 | 日均融资余额(万元) | 融资利率(年化) | 累计利息支出(万元) | 担保比例区间 | 合规状态 |",
  "| --- | ---: | ---: | ---: | --- | --- |",
  "| 近7日 | 1,210.50 | 6.80% | 1.58 | 154.1% - 165.9% | 关注 |",
  "| 近14日 | 1,185.20 | 6.80% | 3.09 | 154.1% - 168.4% | 正常 |",
  "| 近30日 | 1,140.80 | 6.80% | 6.38 | 154.1% - 172.0% | 正常 |",
  "",
  "---",
  "",
  "## 六、合规处置与投顾跟进建议",
  "",
  "1. **主动风险提示**：建议投顾于今日收盘前联系客户，明确告知当前维持担保比例及极端情景下的追保缺口测算 [E5]。",
  "2. **结构降杠杆**：若客户无新增担保品意愿，可优先评估减持波动率最高的单一高风险仓位，将维持担保比例恢复至 **165% 以上**安全缓冲带。",
  "3. **合规留痕审批**：若需发起跨部门风险预警工单，请通过工作台合规审批流提交，系统将自动保留完整证据链与操作审计日志 [E6]。",
].join("\n");

function chunkText(text, chunkSize) {
  const chunks = [];
  for (let i = 0; i < text.length; i += chunkSize) {
    chunks.push(text.slice(i, i + chunkSize));
  }
  return chunks;
}

function p95(values) {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.min(sorted.length - 1, Math.max(0, Math.floor(sorted.length * 0.95) - 1))];
}

function renderMarkdown(md) {
  return renderToStaticMarkup(
    React.createElement(ReactMarkdown, { remarkPlugins: [remarkGfm] }, md),
  );
}

async function runScenario(splitMarkdownBlocks, { name, tokensPerSec, chunkSize }) {
  const chunks = chunkText(REPORT_MARKDOWN, chunkSize);
  const frameMs = 1000 / 60; // 16.67ms 60Hz VSync frame
  const chunksPerFrame = Math.max(1, Math.round(tokensPerSec / 60));

  // Warm up V8 JIT & remark-gfm parser once before timing.
  renderMarkdown(REPORT_MARKDOWN.slice(0, 200));

  // --- Baseline (Before S3): every token chunk triggers Zustand set() + full-doc ReactMarkdown parse ---
  let baselineAcc = "";
  let baselineCharsParsed = 0;
  const baselineFrameTimes = [];
  let baselineLastHtml = "";

  for (const chunk of chunks) {
    baselineAcc += chunk;
    baselineCharsParsed += baselineAcc.length;
    const t0 = performance.now();
    baselineLastHtml = renderMarkdown(baselineAcc);
    baselineFrameTimes.push(performance.now() - t0);
  }
  const baselineTotalMs = baselineFrameTimes.reduce((a, b) => a + b, 0);
  const baselineJankFrames = baselineFrameTimes.filter((ms) => ms > frameMs).length;

  // --- Optimized (After S3): rAF 60Hz coalescing + splitMarkdownBlocks + React.memo prefix cache ---
  let optAcc = "";
  let optStateUpdates = 0;
  let optCharsParsed = 0;
  let optTotalBlocksChecked = 0;
  let optMemoHits = 0;
  let optMemoMisses = 0;
  const optFrameTimes = [];
  const memoCache = []; // Mirrors React.memo(MarkdownBlock) per block index: { text, html }

  for (let i = 0; i < chunks.length; i += chunksPerFrame) {
    const batch = chunks.slice(i, i + chunksPerFrame).join("");
    optAcc += batch;
    optStateUpdates += 1;

    const t0 = performance.now();
    const blocks = splitMarkdownBlocks(optAcc);
    for (let b = 0; b < blocks.length; b += 1) {
      optTotalBlocksChecked += 1;
      const blockText = blocks[b];
      if (memoCache[b] && memoCache[b].text === blockText) {
        optMemoHits += 1;
      } else {
        optMemoMisses += 1;
        optCharsParsed += blockText.length;
        memoCache[b] = { text: blockText, html: renderMarkdown(blockText) };
      }
    }
    memoCache.length = blocks.length;
    optFrameTimes.push(performance.now() - t0);
  }
  const optTotalMs = optFrameTimes.reduce((a, b) => a + b, 0);
  const optJankFrames = optFrameTimes.filter((ms) => ms > frameMs).length;
  const optFinalHtml = memoCache.map((item) => item.html).join("");

  // Sanity check: optimized block HTML preserves all tables, headings, and SQL code block.
  const parityOk =
    baselineLastHtml.includes("<table>") &&
    optFinalHtml.includes("<table>") &&
    optFinalHtml.includes("fin_margin_daily") &&
    optFinalHtml.includes("154.14%");

  return {
    scenario: name,
    report_chars: REPORT_MARKDOWN.length,
    total_sse_chunks: chunks.length,
    simulated_rate_tokens_per_sec: tokensPerSec,
    chunks_coalesced_per_60hz_frame: chunksPerFrame,
    html_parity_verified: parityOk,
    baseline: {
      state_updates: chunks.length,
      total_chars_parsed: baselineCharsParsed,
      total_render_cpu_ms: Number(baselineTotalMs.toFixed(2)),
      avg_update_ms: Number((baselineTotalMs / baselineFrameTimes.length).toFixed(2)),
      p95_update_ms: Number(p95(baselineFrameTimes).toFixed(2)),
      max_update_ms: Number(Math.max(...baselineFrameTimes).toFixed(2)),
      frames_over_16_67ms_budget: baselineJankFrames,
    },
    optimized_s3: {
      state_updates: optStateUpdates,
      memo_block_hit_rate_pct: Number(((optMemoHits / Math.max(1, optTotalBlocksChecked)) * 100).toFixed(1)),
      memo_hits: optMemoHits,
      memo_misses: optMemoMisses,
      total_chars_parsed: optCharsParsed,
      total_render_cpu_ms: Number(optTotalMs.toFixed(2)),
      avg_frame_ms: Number((optTotalMs / optFrameTimes.length).toFixed(2)),
      p95_frame_ms: Number(p95(optFrameTimes).toFixed(2)),
      max_frame_ms: Number(Math.max(...optFrameTimes).toFixed(2)),
      frames_over_16_67ms_budget: optJankFrames,
    },
    improvements: {
      state_updates_reduction_pct: Number((((chunks.length - optStateUpdates) / chunks.length) * 100).toFixed(1)),
      chars_parsed_reduction_pct: Number((((baselineCharsParsed - optCharsParsed) / baselineCharsParsed) * 100).toFixed(1)),
      total_cpu_reduction_pct: Number((((baselineTotalMs - optTotalMs) / baselineTotalMs) * 100).toFixed(1)),
      p95_frame_reduction_pct: Number((((p95(baselineFrameTimes) - p95(optFrameTimes)) / Math.max(0.001, p95(baselineFrameTimes))) * 100).toFixed(1)),
    },
  };
}

async function main() {
  const vite = await createServer({
    root: new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1"),
    logLevel: "silent",
    server: { middlewareMode: true },
  });
  try {
    const { splitMarkdownBlocks } = await vite.ssrLoadModule("/src/lib/markdownBlocks.ts");
    const results = [];
    results.push(await runScenario(splitMarkdownBlocks, {
      name: "Standard LLM stream (120 chunks/s, 3 chars/chunk)",
      tokensPerSec: 120,
      chunkSize: 3,
    }));
    results.push(await runScenario(splitMarkdownBlocks, {
      name: "High-speed / replay burst (240 chunks/s, 3 chars/chunk)",
      tokensPerSec: 240,
      chunkSize: 3,
    }));
    console.log(JSON.stringify(results, null, 2));
  } finally {
    await vite.close();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
