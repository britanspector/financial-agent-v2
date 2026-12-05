import { ApiError, apiFetch } from "@/api/client";
import { useAuthStore } from "@/stores/useAuthStore";
import type { ChatRequest, ChatStreamEvent } from "@/types/api";

export interface ParsedSseEvent { event: string; data: string; id?: string }

function parseBlock(block: string): ParsedSseEvent | null {
  let event = "message";
  let id: string | undefined;
  const data: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue;
    const separator = line.indexOf(":");
    const field = separator === -1 ? line : line.slice(0, separator);
    let value = separator === -1 ? "" : line.slice(separator + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value;
    else if (field === "data") data.push(value);
    else if (field === "id") id = value;
  }
  if (data.length === 0) return null;
  return { event, data: data.join("\n"), ...(id === undefined ? {} : { id }) };
}

export async function* parseSseLines(chunks: AsyncIterable<string>): AsyncGenerator<ParsedSseEvent> {
  let buffer = "";
  for await (const chunk of chunks) {
    buffer += chunk;
    while (true) {
      const boundary = /\r?\n\r?\n/.exec(buffer);
      if (!boundary || boundary.index === undefined) break;
      const block = buffer.slice(0, boundary.index);
      buffer = buffer.slice(boundary.index + boundary[0].length);
      const parsed = parseBlock(block);
      if (parsed) yield parsed;
    }
  }
  const trailing = parseBlock(buffer);
  if (trailing) yield trailing;
}

async function* decodedChunks(stream: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value) yield decoder.decode(value, { stream: true });
    }
    const tail = decoder.decode();
    if (tail) yield tail;
  } finally { reader.releaseLock(); }
}

export function decodeEvent(event: ParsedSseEvent): ChatStreamEvent | null {
  const payload = JSON.parse(event.data) as Record<string, unknown>;
  switch (event.event) {
    case "session_info":
    case "node_start":
    case "node_end":
    case "token":
    case "evidence":
    case "approval_required":
    case "done":
    case "error":
      return { type: event.event, ...payload } as ChatStreamEvent;
    default:
      return null;
  }
}

async function consumeStreamResponse(
  response: Response,
  onEvent: (event: ChatStreamEvent, eventId?: number) => void | Promise<void>,
  signal?: AbortSignal,
): Promise<void> {
  if (response.status === 401) useAuthStore.getState().logout();
  if (!response.ok) {
    let detail: unknown;
    try { detail = (await response.json()).detail; } catch { detail = response.statusText; }
    throw new ApiError(typeof detail === "string" ? detail : `流式请求失败 (${response.status})`, response.status, detail);
  }
  if (!response.body) throw new Error("浏览器未提供可读的流式响应");
  let terminal = false;
  for await (const parsed of parseSseLines(decodedChunks(response.body))) {
    if (signal?.aborted) return;
    const event = decodeEvent(parsed);
    const numericId = parsed.id && /^\d+$/.test(parsed.id) ? Number(parsed.id) : undefined;
    if (event) {
      terminal ||= event.type === "done" || event.type === "error" || event.type === "approval_required";
      await onEvent(event, numericId);
    }
  }
  if (!terminal && !signal?.aborted) throw new Error("Chat stream disconnected before completion.");
}

export async function streamChat(
  payload: ChatRequest,
  onEvent: (event: ChatStreamEvent, eventId?: number) => void | Promise<void>,
  signal?: AbortSignal,
): Promise<void> {
  const token = useAuthStore.getState().token;
  const response = await fetch("/api/chat/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify(payload),
    signal,
  });
  await consumeStreamResponse(response, onEvent, signal);
}

export async function resumeChatStream(
  runId: string,
  afterId: number,
  onEvent: (event: ChatStreamEvent, eventId?: number) => void | Promise<void>,
  signal?: AbortSignal,
): Promise<void> {
  const token = useAuthStore.getState().token;
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (afterId > 0) headers["Last-Event-ID"] = String(afterId);
  const response = await fetch(`/api/chat/runs/${encodeURIComponent(runId)}/stream?after_id=${afterId}`, {
    method: "GET",
    headers,
    signal,
  });
  await consumeStreamResponse(response, onEvent, signal);
}

export function stopChatStream(runId: string): Promise<{ found: boolean; stopped: boolean; status: string }> {
  return apiFetch(`/api/chat/runs/${encodeURIComponent(runId)}/stop`, { method: "POST" });
}

export function getActiveChatRun(sessionId: number): Promise<{ active: boolean; run: { run_id: string; session_id: number; status: string } | null }> {
  return apiFetch(`/api/chat/sessions/${sessionId}/active-run`);
}
