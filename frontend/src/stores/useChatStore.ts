import { create } from "zustand";
import { apiFetch } from "@/api/client";
import { getActiveChatRun, resumeChatStream, stopChatStream, streamChat } from "@/api/sse";
import type { ChatMessage, ChatStreamEvent, EvidenceMap, PendingApprovalPayload, RetrievalMode, Session, TraceNode } from "@/types/api";

export type DrawerTab = "evidence" | "graph" | "budget";
export interface LiveNode extends TraceNode { status: "running" | "done" | "error" }

/**
 * Coalesces high-frequency SSE token chunks into at most 1 Zustand state flush per browser animation frame (~16.6ms).
 */
export function createFrameTokenBatcher(onFlush: (chunk: string) => void) {
  let pending = "";
  let rafId: number | null = null;
  let timerId: ReturnType<typeof setTimeout> | null = null;

  const flushNow = () => {
    if (rafId !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
    if (timerId !== null) {
      clearTimeout(timerId);
      timerId = null;
    }
    if (!pending) return;
    const chunk = pending;
    pending = "";
    onFlush(chunk);
  };

  const push = (delta: string) => {
    if (!delta) return;
    pending += delta;
    if (rafId !== null || timerId !== null) return;
    if (typeof requestAnimationFrame === "function") {
      rafId = requestAnimationFrame(() => {
        rafId = null;
        flushNow();
      });
    } else {
      timerId = setTimeout(() => {
        timerId = null;
        flushNow();
      }, 16);
    }
  };

  return { push, flushNow };
}

interface ChatState {
  sessions: Session[];
  activeSessionId: number | null;
  messages: ChatMessage[];
  retrievalMode: RetrievalMode;
  isStreaming: boolean;
  isReconnecting: boolean;
  activeRunId: string | null;
  streamingAnswer: string;
  liveNodes: LiveNode[];
  abortController: AbortController | null;
  drawerOpen: boolean;
  drawerTab: DrawerTab;
  selectedMessageId: number | null;
  activeEvidenceId: string | null;
  error: string | null;
  loadSessions: () => Promise<void>;
  createSession: () => Promise<void>;
  selectSession: (id: number) => Promise<void>;
  refreshActiveSession: () => Promise<void>;
  deleteSession: (id: number) => Promise<void>;
  setRetrievalMode: (mode: RetrievalMode) => void;
  setDrawer: (open: boolean, tab?: DrawerTab) => void;
  inspectMessage: (messageId: number, tab?: DrawerTab, evidenceId?: string | null) => void;
  sendMessage: (message: string) => Promise<void>;
  resumeActiveRun: (runId: string, sessionId: number) => Promise<void>;
  stopStreaming: () => Promise<void>;
  reset: () => void;
}

const initialState = {
  sessions: [] as Session[], activeSessionId: null as number | null, messages: [] as ChatMessage[], retrievalMode: "auto" as RetrievalMode,
  isStreaming: false, isReconnecting: false, activeRunId: null as string | null, streamingAnswer: "", liveNodes: [] as LiveNode[],
  abortController: null as AbortController | null, drawerOpen: true, drawerTab: "evidence" as DrawerTab,
  selectedMessageId: null as number | null, activeEvidenceId: null as string | null, error: null as string | null,
};

async function fetchMessages(id: number) { return apiFetch<ChatMessage[]>(`/api/sessions/${id}/messages`); }

function createStreamProcessor(
  get: () => ChatState,
  set: (partial: Partial<ChatState> | ((state: ChatState) => Partial<ChatState>)) => void,
) {
  let evidence: EvidenceMap = {};
  let pendingApproval: PendingApprovalPayload | null = null;
  let lastEventId = 0;
  let receivedTerminal = false;
  const batcher = createFrameTokenBatcher((chunk) => {
    set((state) => ({ streamingAnswer: state.streamingAnswer + chunk }));
  });

  const handleEvent = async (event: ChatStreamEvent, eventId?: number) => {
    if (eventId !== undefined && eventId > lastEventId) lastEventId = eventId;
    if (event.type === "session_info") {
      set({ activeSessionId: event.session_id, ...(event.run_id ? { activeRunId: event.run_id } : {}) });
    } else if (event.type === "node_start") {
      set((state) => ({ liveNodes: [...state.liveNodes, { node: event.node, status: "running" }] }));
    } else if (event.type === "node_end") {
      set((state) => {
        const nodes = [...state.liveNodes];
        let index = -1;
        for (let cursor = nodes.length - 1; cursor >= 0; cursor -= 1) {
          if (nodes[cursor].node === event.node && nodes[cursor].status === "running") { index = cursor; break; }
        }
        const { type: _type, ...nodeEvent } = event;
        const finished: LiveNode = { ...nodeEvent, status: event.error ? "error" : "done" };
        if (index >= 0) nodes[index] = finished; else nodes.push(finished);
        return { liveNodes: nodes };
      });
    } else if (event.type === "token") {
      batcher.push(event.delta);
    } else if (event.type === "evidence") {
      evidence = event.evidence;
    } else if (event.type === "approval_required") {
      batcher.flushNow();
      const { type: _type, message_id, ...payload } = event;
      pendingApproval = payload;
      const assistant: ChatMessage = {
        id: message_id, role: "assistant", content: payload.summary,
        metadata_json: {
          status: "pending_approval",
          approval_id: payload.approval_id,
          approval: { ...payload, status: "pending" },
          trace: [
            ...get().liveNodes.map(({ status: _status, ...node }) => node),
            ...(get().liveNodes.some((node) => node.node === "human_approval") ? [] : [{ node: "human_approval" }]),
          ],
        },
        created_at: new Date().toISOString(),
      };
      set((state) => ({ messages: [...state.messages, assistant], streamingAnswer: "" }));
    } else if (event.type === "done" && event.status === "pending_approval") {
      batcher.flushNow();
      receivedTerminal = true;
      set((state) => ({
        messages: state.messages.map((item) => item.id === event.message_id ? {
          ...item,
          content: event.answer ?? item.content,
          metadata_json: {
            ...item.metadata_json,
            evidence: event.evidence ?? evidence,
            trace: event.trace ?? item.metadata_json.trace,
            usage: event.usage,
            guard_flags: event.guard_flags,
            llm_calls: event.llm_calls ?? [],
            context_metrics: event.context_metrics,
            trace_edges: event.trace_edges ?? [],
          },
        } : item),
      }));
    } else if (event.type === "done" && !pendingApproval) {
      batcher.flushNow();
      receivedTerminal = true;
      const finalContent = event.answer ?? get().streamingAnswer;
      const messageId = event.message_id ?? -Date.now();
      const assistant: ChatMessage = {
        id: messageId,
        role: "assistant",
        content: finalContent,
        metadata_json: {
          status: event.status,
          stopped_by_user: event.status === "stopped_by_user",
          evidence: event.evidence ?? evidence,
          trace: event.trace ?? get().liveNodes.map(({ status: _status, ...node }) => node),
          usage: event.usage,
          guard_flags: event.guard_flags,
          llm_calls: event.llm_calls ?? [],
          context_metrics: event.context_metrics,
          trace_edges: event.trace_edges ?? [],
        },
        created_at: new Date().toISOString(),
      };
      set((state) => ({
        messages: state.messages.some((m) => m.id === messageId)
          ? state.messages.map((m) => (m.id === messageId ? assistant : m))
          : [...state.messages, assistant],
        streamingAnswer: "",
      }));
    } else if (event.type === "error") {
      batcher.flushNow();
      receivedTerminal = true;
      throw new Error(event.message);
    }
  };

  return {
    handleEvent,
    flushNow: batcher.flushNow,
    getLastEventId: () => lastEventId,
    isTerminal: () => receivedTerminal,
  };
}

export const useChatStore = create<ChatState>((set, get) => ({
  ...initialState,
  loadSessions: async () => set({ sessions: await apiFetch<Session[]>("/api/sessions") }),
  createSession: async () => {
    get().abortController?.abort();
    const session = await apiFetch<Session>("/api/sessions", { method: "POST", body: JSON.stringify({ title: "新建会话" }) });
    set((state) => ({
      sessions: [session, ...state.sessions],
      activeSessionId: session.id,
      messages: [],
      isStreaming: false,
      isReconnecting: false,
      activeRunId: null,
      streamingAnswer: "",
      liveNodes: [],
      selectedMessageId: null,
      activeEvidenceId: null,
      error: null,
    }));
  },
  selectSession: async (id) => {
    // Switching away detaches the SSE viewer without killing the background generation run.
    get().abortController?.abort();
    set({
      activeSessionId: id,
      messages: [],
      isStreaming: false,
      isReconnecting: false,
      activeRunId: null,
      streamingAnswer: "",
      liveNodes: [],
      selectedMessageId: null,
      activeEvidenceId: null,
      error: null,
    });
    try {
      const [messages, activeInfo] = await Promise.all([
        fetchMessages(id),
        getActiveChatRun(id).catch(() => ({ active: false, run: null })),
      ]);
      if (get().activeSessionId !== id) return;
      set({ messages });
      if (activeInfo.active && activeInfo.run?.run_id) {
        void get().resumeActiveRun(activeInfo.run.run_id, id);
      }
    } catch (error) { set({ error: error instanceof Error ? error.message : "会话加载失败" }); }
  },
  refreshActiveSession: async () => {
    const id = get().activeSessionId;
    if (id === null) return;
    try { set({ messages: await fetchMessages(id), error: null }); }
    catch (error) { set({ error: error instanceof Error ? error.message : "会话刷新失败" }); }
  },
  deleteSession: async (id) => {
    await apiFetch<{ deleted: boolean }>(`/api/sessions/${id}`, { method: "DELETE" });
    const wasActive = get().activeSessionId === id;
    set((state) => ({ sessions: state.sessions.filter((item) => item.id !== id), ...(wasActive ? { activeSessionId: null, messages: [], selectedMessageId: null } : {}) }));
  },
  setRetrievalMode: (retrievalMode) => set({ retrievalMode }),
  setDrawer: (drawerOpen, drawerTab) => set({ drawerOpen, ...(drawerTab ? { drawerTab } : {}) }),
  inspectMessage: (selectedMessageId, drawerTab = "evidence", activeEvidenceId = null) => set({ selectedMessageId, drawerTab, activeEvidenceId, drawerOpen: true }),

  resumeActiveRun: async (runId, sessionId) => {
    if (get().isStreaming) return;
    const controller = new AbortController();
    const processor = createStreamProcessor(get, set);
    set({ isStreaming: true, isReconnecting: true, activeRunId: runId, streamingAnswer: "", liveNodes: [], abortController: controller, error: null });
    try {
      await resumeChatStream(runId, 0, processor.handleEvent, controller.signal);
      processor.flushNow();
      if (get().activeSessionId === sessionId) {
        await get().refreshActiveSession();
      }
    } catch (error) {
      if (!(error instanceof DOMException && error.name === "AbortError")) {
        set({ error: error instanceof Error ? error.message : "恢复流式对话失败" });
      }
    } finally {
      processor.flushNow();
      set({ isStreaming: false, isReconnecting: false, activeRunId: null, streamingAnswer: "", abortController: null });
    }
  },

  sendMessage: async (rawMessage) => {
    const message = rawMessage.trim();
    if (!message || get().isStreaming) return;
    const controller = new AbortController();
    const submittedSessionId = get().activeSessionId;
    const userMessage: ChatMessage = { id: -Date.now(), role: "user", content: message, metadata_json: {}, created_at: new Date().toISOString() };
    const processor = createStreamProcessor(get, set);
    set((state) => ({
      messages: [...state.messages, userMessage],
      isStreaming: true,
      isReconnecting: false,
      activeRunId: null,
      streamingAnswer: "",
      liveNodes: [],
      abortController: controller,
      error: null,
    }));

    try {
      try {
        await streamChat({ session_id: submittedSessionId, message, retrieval_mode: get().retrievalMode }, processor.handleEvent, controller.signal);
      } catch (firstErr) {
        if (firstErr instanceof DOMException && firstErr.name === "AbortError") throw firstErr;
        const runId = get().activeRunId;
        if (!runId || processor.isTerminal()) throw firstErr;

        // Transient network drop: automatically reconnect via Last-Event-ID up to 2 times.
        let recovered = false;
        let lastErr: unknown = firstErr;
        for (let attempt = 0; attempt < 2; attempt += 1) {
          set({ isReconnecting: true });
          await new Promise((resolve) => setTimeout(resolve, 500 * (attempt + 1)));
          if (controller.signal.aborted) break;
          try {
            await resumeChatStream(runId, processor.getLastEventId(), processor.handleEvent, controller.signal);
            recovered = true;
            break;
          } catch (retryErr) {
            lastErr = retryErr;
            if (retryErr instanceof DOMException && retryErr.name === "AbortError") throw retryErr;
          }
        }
        if (!recovered) throw lastErr;
      }
      processor.flushNow();
      await get().loadSessions();
    } catch (error) {
      processor.flushNow();
      if (error instanceof DOMException && error.name === "AbortError") {
        // Preserve already-rendered partial text locally if user aborted before backend stop finished.
        const partial = get().streamingAnswer.trim();
        if (partial && !processor.isTerminal()) {
          set((state) => ({
            messages: [
              ...state.messages,
              {
                id: -Date.now(),
                role: "assistant",
                content: partial,
                metadata_json: { status: "stopped_by_user", stopped_by_user: true, trace: state.liveNodes.map(({ status: _s, ...n }) => n) },
                created_at: new Date().toISOString(),
              },
            ],
          }));
        }
      } else {
        set({ error: error instanceof Error ? error.message : "对话请求失败" });
      }
    } finally {
      processor.flushNow();
      set({ isStreaming: false, isReconnecting: false, activeRunId: null, streamingAnswer: "", abortController: null });
    }
  },

  stopStreaming: async () => {
    const runId = get().activeRunId;
    if (runId) {
      try {
        await stopChatStream(runId);
        return;
      } catch {
        // Fall back to client-side abort if stop endpoint is unreachable.
      }
    }
    get().abortController?.abort();
  },
  reset: () => { get().abortController?.abort(); set({ ...initialState }); },
}));
