import { afterEach, expect, it, vi } from "vitest";
import { useChatStore } from "@/stores/useChatStore";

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

it("reconnects after premature EOF using the last delivered SSE ID", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(
      frame(1, "session_info", { session_id: 1, run_id: "run-1" }) +
      frame(2, "token", { delta: "first" }),
    ))
    .mockResolvedValueOnce(new Response(frame(3, "done", { message_id: 10, answer: "first and last" })))
    .mockResolvedValueOnce(Response.json([]));
  vi.stubGlobal("fetch", fetchMock);

  const send = useChatStore.getState().sendMessage("Question");
  await vi.advanceTimersByTimeAsync(1000);
  await send;

  expect(fetchMock.mock.calls[1][0]).toBe("/api/chat/runs/run-1/stream?after_id=2");
  expect(new Headers(fetchMock.mock.calls[1][1].headers).get("Last-Event-ID")).toBe("2");
  expect(useChatStore.getState().messages.at(-1)?.content).toBe("first and last");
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
