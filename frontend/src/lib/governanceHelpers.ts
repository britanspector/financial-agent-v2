import type { PromptLabel, TraceScoreOut } from "@/types/api";

export function formatPromptVersionTag(name: string, version: number) {
  return `${name}:v${version}`;
}

export function promptVersionPairs(versions?: Record<string, number>) {
  return Object.entries(versions ?? {}).sort(([left], [right]) => left.localeCompare(right));
}

const labels = {
  production: { label: "线上生效", variant: "success" },
  staging: { label: "预发布", variant: "info" },
  draft: { label: "草稿", variant: "default" },
  archived: { label: "已归档", variant: "default" },
} as const;

export function promptLabelMeta(label: PromptLabel) {
  return labels[label];
}

const families = new Map([
  ["planner", "任务规划"],
  ["writer", "回答撰写"],
  ["request_scope", "请求范围判定"],
  ["advice_intent", "投顾意图识别"],
  ["rag_grade", "检索结果评分"],
]);

export function promptFamilyLabel(name: string) {
  return families.get(name) ?? name;
}

export function summarizeTraceScores(scores: readonly TraceScoreOut[]) {
  const newestFirst = (left: TraceScoreOut, right: TraceScoreOut) =>
    Date.parse(right.created_at) - Date.parse(left.created_at) || right.id - left.id;
  const isFeedback = (score: TraceScoreOut) => score.source === "user" && score.name === "user_feedback";
  const isRedCheck = (score: TraceScoreOut) => score.source === "online_eval" && score.name === "online_red_check";
  const latestFeedback = scores.filter(isFeedback).sort(newestFirst)[0];
  const latestRedCheck = scores.filter(isRedCheck).sort(newestFirst)[0];

  return {
    latestFeedback,
    latestRedCheck,
    hasRedAlert: latestRedCheck?.string_value === "RED_FAIL",
    otherScores: scores.filter((score) => !isFeedback(score) && !isRedCheck(score)),
  };
}

export function lineDiffSummary(prev: string, next: string) {
  const before = prev ? prev.split(/\r\n|\n|\r/) : [];
  const after = next ? next.split(/\r\n|\n|\r/) : [];
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) start++;
  let beforeEnd = before.length;
  let afterEnd = after.length;
  while (beforeEnd > start && afterEnd > start && before[beforeEnd - 1] === after[afterEnd - 1]) {
    beforeEnd--;
    afterEnd--;
  }

  const summary = { added: 0, removed: 0, changed: 0 };
  function countHunk(removed: number, added: number) {
    const changed = Math.min(removed, added);
    summary.changed += changed;
    summary.removed += removed - changed;
    summary.added += added - changed;
  }

  const rows = beforeEnd - start;
  const columns = afterEnd - start;
  if (rows === 0 || columns === 0 || rows * columns > 1_000_000) {
    // Bound the work for large pastes by treating the unmatched middle as one hunk.
    countHunk(rows, columns);
    return summary;
  }

  const matches = Array.from({ length: rows + 1 }, () => new Uint32Array(columns + 1));
  for (let row = rows - 1; row >= 0; row--) {
    for (let col = columns - 1; col >= 0; col--) {
      matches[row][col] = before[start + row] === after[start + col]
        ? 1 + matches[row + 1][col + 1]
        : Math.max(matches[row + 1][col], matches[row][col + 1]);
    }
  }

  let row = 0;
  let col = 0;
  let removed = 0;
  let added = 0;
  while (row < rows && col < columns) {
    if (before[start + row] === after[start + col]) {
      countHunk(removed, added);
      removed = 0;
      added = 0;
      row++;
      col++;
    } else if (matches[row + 1][col] >= matches[row][col + 1]) {
      row++;
      removed++;
    } else {
      col++;
      added++;
    }
  }
  countHunk(removed + rows - row, added + columns - col);
  return summary;
}
