import { asTraceRecord, formatTraceJson, promptMessages } from "@/lib/traceTree";
import type { AgentObservationOut, PlaygroundMessage, PlaygroundRunOut } from "@/types/api";

export type PlaygroundResult = Omit<PlaygroundRunOut, "model_requested" | "executed_at">;

export function initialPlaygroundDraft(observation: AgentObservationOut) {
  const input = asTraceRecord(observation.input_json);
  const output = asTraceRecord(observation.output_json);
  const messages = promptMessages(observation.input_json).flatMap(({ role, content }): PlaygroundMessage[] =>
    role === "system" || role === "user" || role === "assistant" ? [{ role, content }] : [],
  );
  const baseline: PlaygroundResult = {
    model_used: observation.model ?? observation.requested_model ?? "",
    raw_output: formatTraceJson(output?.raw ?? observation.output_json ?? ""),
    parsed_json: asTraceRecord(output?.parsed ?? null),
    parse_error: typeof output?.parse_error === "string" ? output.parse_error : null,
    prompt_tokens: observation.prompt_tokens,
    completion_tokens: observation.completion_tokens,
    cached_tokens: observation.cached_tokens,
    cache_hit_rate: observation.prompt_tokens ? observation.cached_tokens / observation.prompt_tokens : 0,
    latency_ms: observation.duration_ms,
  };
  const responseFormatMode = asTraceRecord(input?.response_format ?? null)?.type === "json_object"
    ? "json_object" : "text";
  return {
    messages,
    model: typeof input?.model === "string" ? input.model : baseline.model_used,
    temperature: typeof input?.temperature === "number" ? input.temperature : 0,
    responseFormatMode,
    baseline,
  } as const;
}

export function formatSignedDelta(next: number, prev: number, unit: string) {
  const delta = next - prev;
  return {
    text: `${delta > 0 ? "+" : ""}${delta} ${unit}`,
    tone: delta < 0 ? "better" : delta > 0 ? "worse" : "neutral",
  } as const;
}

export function parseLinesList(raw: string): string[] {
  return raw.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
}

export function parseCommaList(raw: string): string[] {
  return [...new Set(raw.split(/[,，]/).map((part) => part.trim()).filter(Boolean))];
}
