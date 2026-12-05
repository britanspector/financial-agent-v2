/**
 * Splits streaming Markdown into stable top-level blocks (paragraphs, headings, fenced code blocks, GFM tables)
 * so React.memo skips re-parsing already-finished blocks during token streaming (O(N^2) -> O(1) incremental work).
 */
export function splitMarkdownBlocks(content: string): string[] {
  if (!content) return [];
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const blocks: string[] = [];
  let current: string[] = [];
  let inFence = false;
  let fenceChar = "";

  const flush = () => {
    if (current.length > 0) {
      const text = current.join("\n").trimEnd();
      if (text.trim().length > 0) blocks.push(text);
      current = [];
    }
  };

  for (const line of lines) {
    const trimmed = line.trim();
    const fenceMatch = /^(`{3,}|~{3,})/.exec(trimmed);
    if (fenceMatch) {
      if (!inFence) {
        inFence = true;
        fenceChar = fenceMatch[1][0];
      } else if (trimmed.startsWith(fenceChar.repeat(3))) {
        inFence = false;
        fenceChar = "";
      }
      current.push(line);
      continue;
    }
    if (inFence) {
      current.push(line);
      continue;
    }
    if (trimmed === "") {
      flush();
      continue;
    }
    // Markdown headings and thematic breaks are standalone single-line blocks.
    if (/^#{1,6}\s/.test(trimmed) || /^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      flush();
      blocks.push(line.trimEnd());
      continue;
    }
    current.push(line);
  }
  flush();
  return blocks;
}
