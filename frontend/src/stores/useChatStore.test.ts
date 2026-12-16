import { afterEach, expect, it, vi } from "vitest";
import { useChatStore } from "@/stores/useChatStore";
import type { WorkbenchBootstrapResponse } from "@/types/api";

function frame(id: number, event: string, data: object) {
  return `id: ${id}
event: ${event}
data: ${JSON.stringify(data)}

`;
}

afterEach(() => {
  useChatStore.getState().reset();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("submits feedback for a completed answer and keeps the other message metadata", async () => {
  const fetchMock = vi.fn().mockResolvedValue(Response.json({ comment: "核对数据日期" }));
  vi.stubGlobal("fetch", fetchMock);
  useChatStore.setState({ messages: [
    { id: 8, role: "assistant", content: "Answer", metadata_json: { trace_id: "trace-8" }, created_at: "2026-12-15" },
    { id: 9, role: "user", content: "Follow-up", metadata_json: {}, created_at: "2026-12-15" },
  ] });

  await useChatStore.getState().submitFeedback(8, "thumbs_down", "核对数据日期");

  expect(fetchMock).toHaveBeenCalledWith("/api/chat/messages/8/feedback", expect.objectContaining({
    method: "POST", body: JSON.stringify({ rating: "thumbs_down", comment: "核对数据日期" }),
  }));
  expect(useChatStore.getState().messages.map((message) => message.metadata_json)).toEqual([
    { trace_id: "trace-8", feedback: { rating: "thumbs_down", comment: "核对数据日期", updated_at: expect.any(String) } },
    {},
  ]);
  expect(useChatStore.getState().pendingFeedback.size).toBe(0);
});

it("preserves saved feedback when an update fails and allows a retry", async () => {
  const feedback = { rating: "thumbs_up" as const, comment: "Helpful", updated_at: "2026-12-15T10:00:00Z" };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ detail: "Try again" }, { status: 503 })));
  useChatStore.setState({ messages: [
    { id: 8, role: "assistant", content: "Answer", metadata_json: { feedback }, created_at: "2026-12-15" },
  ] });

  await expect(useChatStore.getState().submitFeedback(8, "thumbs_down")).rejects.toThrow("Try again");

  expect(useChatStore.getState().messages[0].metadata_json.feedback).toBe(feedback);
  expect(useChatStore.getState().pendingFeedback.size).toBe(0);
});

it("hydrates bootstrap sessions, selects the first one, and skips listing sessions", async () => {
  const bootstrap = {
    sessions: [
      { id: 3, title: "Recent", created_at: "2026-01-02", updated_at: "2026-01-03" },
      { id: 2, title: "Earlier", created_at: "2026-01-01", updated_at: "2026-01-02" },
    ],
    policies: {
      items: [{ key: "margin_warning_ratio", value: 1.45, category: "risk", version: 1, description: "Warning", updated_by: null, updated_at: "2026-01-01" }],
      values: { margin_warning_ratio: 1.45 },
    },
  } satisfies Pick<WorkbenchBootstrapResponse, "sessions" | "policies">;
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(Response.json([]))
    .mockResolvedValueOnce(Response.json({ active: false, run: null }));
  vi.stubGlobal("fetch", fetchMock);

  await useChatStore.getState().hydrateSessions(bootstrap.sessions);
  expect(useChatStore.getState()).toMatchObject({ activeSessionId: 3, sessions: bootstrap.sessions });
  expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([
    "/api/sessions/3/messages",
    "/api/chat/sessions/3/active-run",
  ]);
  await useChatStore.getState().hydrateSessions([...bootstrap.sessions].reverse());
  expect(useChatStore.getState().activeSessionId).toBe(3);
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it.each([false, true])("keeps a newly created chat when bootstrap arrives (streaming: %s)", async (isStreaming) => {
  const older = { id: 2, title: "Earlier", created_at: "2026-01-01", updated_at: "2026-01-02" };
  const created = { id: 3, title: "New chat", created_at: "2026-01-03", updated_at: "2026-01-03" };
  const fetchMock = vi.fn().mockResolvedValueOnce(Response.json(created));
  vi.stubGlobal("fetch", fetchMock);
  await useChatStore.getState().createSession();
  const controller = new AbortController();
  const streamState = isStreaming
    ? { isStreaming, activeRunId: "new-run", abortController: controller }
    : { isStreaming, activeRunId: null, abortController: null };
  useChatStore.setState(streamState);

  await useChatStore.getState().hydrateSessions([older]);

  expect(useChatStore.getState()).toMatchObject({
    sessions: [created, older], activeSessionId: created.id, ...streamState,
  });
  expect(controller.signal.aborted).toBe(false);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("reconnects after premature EOF using the last delivered SSE ID", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(
      frame(1, "session_info", { session_id: 1, run_id: "run-1" }) +
      frame(2, "token", { delta: "first" }),
    ))
    .mockResolvedValueOnce(new Response(frame(3, "done", { message_id: 10, answer: "first and last", trace_id: "resumed-trace" })))
    .mockResolvedValueOnce(Response.json([]));
  vi.stubGlobal("fetch", fetchMock);

  const send = useChatStore.getState().sendMessage("Question");
  await vi.advanceTimersByTimeAsync(1000);
  await send;

  expect(fetchMock.mock.calls[1][0]).toBe("/api/chat/runs/run-1/stream?after_id=2");
  expect(new Headers(fetchMock.mock.calls[1][1].headers).get("Last-Event-ID")).toBe("2");
  expect(useChatStore.getState().messages.at(-1)?.content).toBe("first and last");
  expect(useChatStore.getState().messages.at(-1)?.metadata_json.trace_id).toBe("resumed-trace");
});

it("merges the final trace ID into the pending approval message", async () => {
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(
      frame(1, "session_info", { session_id: 1, run_id: "approval-run" }) +
      frame(2, "approval_required", { approval_id: 12, message_id: 9, summary: "Approval required" }) +
      frame(3, "done", { message_id: 9, status: "pending_approval", trace_id: "approval-trace" }),
    ))
    .mockResolvedValueOnce(Response.json([]));
  vi.stubGlobal("fetch", fetchMock);

  await useChatStore.getState().sendMessage("Request");

  expect(useChatStore.getState().messages.at(-1)).toMatchObject({
    id: 9, metadata_json: { approval_id: 12, status: "pending_approval", trace_id: "approval-trace" },
  });
});

it("discards a previous session's queued tokens and reconnect cleanup", async () => {
  vi.useFakeTimers();
  const queuedFrames: FrameRequestCallback[] = [];
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => queuedFrames.push(callback));
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  let finishNewFetch!: (response: Response) => void;
  const newFetch = new Promise<Response>((resolve) => { finishNewFetch = resolve; });
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(
      frame(1, "session_info", { session_id: 1, run_id: "old" }) +
      frame(2, "token", { delta: "old token" }),
    ))
    .mockResolvedValueOnce(Response.json([]))
    .mockResolvedValueOnce(Response.json({ active: false, run: null }))
    .mockReturnValueOnce(newFetch)
    .mockResolvedValueOnce(Response.json([]));
  vi.stubGlobal("fetch", fetchMock);

  const oldTurn = useChatStore.getState().sendMessage("Old question");
  await vi.advanceTimersByTimeAsync(0);
  expect(useChatStore.getState().isReconnecting).toBe(true);
  expect(queuedFrames).toHaveLength(1);
  await useChatStore.getState().selectSession(2);
  const newTurn = useChatStore.getState().sendMessage("New question");
  const owner = useChatStore.getState().abortController;

  queuedFrames[0](0);
  await vi.advanceTimersByTimeAsync(1000);
  await oldTurn;
  expect(useChatStore.getState()).toMatchObject({
    activeSessionId: 2, abortController: owner, isStreaming: true, streamingAnswer: "", error: null,
  });
  expect(fetchMock).toHaveBeenCalledTimes(4);

  finishNewFetch(new Response(frame(1, "done", { message_id: 20, answer: "New answer" })));
  await newTurn;
  expect(useChatStore.getState().messages.map((message) => message.content)).toEqual(["New question", "New answer"]);
});
