export interface CitationTextPart {
  type: "text";
  value: string;
}

export interface CitationReferencePart {
  type: "citation";
  value: string;
  evidenceId: string;
}

export type CitationPart = CitationTextPart | CitationReferencePart;

const CITATION_PATTERN = /\[(E\d+)\]/g;

export function extractCitationIds(text: string): string[] {
  return [...new Set(Array.from(text.matchAll(CITATION_PATTERN), (match) => match[1]))];
}

export function splitCitations(text: string): CitationPart[] {
  const parts: CitationPart[] = [];
  let cursor = 0;
  for (const match of text.matchAll(CITATION_PATTERN)) {
    const index = match.index ?? 0;
    if (index > cursor) parts.push({ type: "text", value: text.slice(cursor, index) });
    parts.push({ type: "citation", value: match[0], evidenceId: match[1] });
    cursor = index + match[0].length;
  }
  if (cursor < text.length) parts.push({ type: "text", value: text.slice(cursor) });
  return parts;
}

export function citationsToMarkdown(text: string): string {
  return text.replace(CITATION_PATTERN, "[$1](#evidence-$1)");
}
