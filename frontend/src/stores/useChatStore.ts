import { create } from "zustand";
import { apiFetch } from "@/api/client";
import { streamChat } from "@/api/sse";
import type {
  ChatMessage,
  EvidenceMap,
  RetrievalMode,
  Session,
  TraceNode,
} from "@/types/api";

export type DrawerTab = "evidence" | "trace" | "audit";
export interface LiveNode extends TraceNode {
  status: "running" | "done" | "error";
}

interface ChatState {
  sessions: Session[];
  activeSessionId: number | null;
  messages: ChatMessage[];
  retrievalMode: RetrievalMode;
  isStreaming: boolean;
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
  deleteSession: (id: number) => Promise<void>;
  setRetrievalMode: (mode: RetrievalMode) => void;
  setDrawer: (open: boolean, tab?: DrawerTab) => void;
  inspectMessage: (messageId: number, tab?: DrawerTab, evidenceId?: string | null) => void;
  sendMessage: (message: string) => Promise<void>;
  stopStreaming: () => void;
  reset: () => void;
}

const initialState = {
  sessions: [] as Session[],
  activeSessionId: null as number | null,
  messages: [] as ChatMessage[],
  retrievalMode: "auto" as RetrievalMode,
  isStreaming: false,
  streamingAnswer: "",
  liveNodes: [] as LiveNode[],
  abortController: null as AbortController | null,
  drawerOpen: true,
  drawerTab: "evidence" as DrawerTab,
  selectedMessageId: null as number | null,
  activeEvidenceId: null as string | null,
  error: null as string | null,
};

export const useChatStore = create<ChatState>((set, get) => ({
  ...initialState,
  loadSessions: async () => {
    const sessions = await apiFetch<Session[]>("/api/sessions");
    set({ sessions });
  },
  createSession: async () => {
    if (get().isStreaming) get().stopStreaming();
    const session = await apiFetch<Session>("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ title: "新建会话" }),
    });
    set((state) => ({
      sessions: [session, ...state.sessions],
      activeSessionId: session.id,
      messages: [],
      selectedMessageId: null,
      activeEvidenceId: null,
      error: null,
    }));
  },
  selectSession: async (id) => {
    if (get().isStreaming) get().stopStreaming();
    set({ activeSessionId: id, messages: [], selectedMessageId: null, activeEvidenceId: null, error: null });
    try {
      const messages = await apiFetch<ChatMessage[]>(`/api/sessions/${id}/messages`);
      if (get().activeSessionId === id) set({ messages });
    } catch (error) {
      set({ error: error instanceof Error ? error.message : "会话加载失败" });
    }
  },
  deleteSession: async (id) => {
    await apiFetch<{ deleted: boolean }>(`/api/sessions/${id}`, { method: "DELETE" });
    const wasActive = get().activeSessionId === id;
    set((state) => ({
      sessions: state.sessions.filter((session) => session.id !== id),
      ...(wasActive ? { activeSessionId: null, messages: [], selectedMessageId: null } : {}),
    }));
  },
  setRetrievalMode: (retrievalMode) => set({ retrievalMode }),
  setDrawer: (drawerOpen, drawerTab) => set({ drawerOpen, ...(drawerTab ? { drawerTab } : {}) }),
  inspectMessage: (selectedMessageId, drawerTab = "evidence", activeEvidenceId = null) =>
    set({ selectedMessageId, drawerTab, activeEvidenceId, drawerOpen: true }),
  sendMessage: async (rawMessage) => {
    const message = rawMessage.trim();
    if (!message || get().isStreaming) return;
    const controller = new AbortController();
    const submittedSessionId = get().activeSessionId;
    const userMessage: ChatMessage = {
      id: -Date.now(),
      role: "user",
      content: message,
      metadata_json: {},
      created_at: new Date().toISOString(),
    };
    let evidence: EvidenceMap = {};
    set((state) => ({
      messages: [...state.messages, userMessage],
      isStreaming: true,
      streamingAnswer: "",
      liveNodes: [],
      abortController: controller,
      error: null,
    }));
    try {
      await streamChat(
        { session_id: submittedSessionId, message, retrieval_mode: get().retrievalMode },
        async (event) => {
          if (event.type === "session_info") set({ activeSessionId: event.session_id });
          else if (event.type === "node_start") {
            set((state) => ({ liveNodes: [...state.liveNodes, { node: event.node, status: "running" }] }));
          } else if (event.type === "node_end") {
            set((state) => {
              const nodes = [...state.liveNodes];
              let index = -1;
              for (let cursor = nodes.length - 1; cursor >= 0; cursor -= 1) {
                if (nodes[cursor].node === event.node && nodes[cursor].status === "running") {
                  index = cursor;
                  break;
                }
              }
              const { type: _type, ...nodeEvent } = event;
              const finished: LiveNode = { ...nodeEvent, status: event.error ? "error" : "done" };
              if (index >= 0) nodes[index] = finished;
              else nodes.push(finished);
              return { liveNodes: nodes };
            });
          } else if (event.type === "token") {
            set((state) => ({ streamingAnswer: state.streamingAnswer + event.delta }));
          } else if (event.type === "evidence") {
            evidence = event.evidence;
          } else if (event.type === "done") {
            const trace = get().liveNodes.map(({ status: _status, ...node }) => node);
            const assistant: ChatMessage = {
              id: event.message_id,
              role: "assistant",
              content: event.answer,
              metadata_json: { evidence, trace, usage: event.usage, guard_flags: event.guard_flags },
              created_at: new Date().toISOString(),
            };
            set((state) => ({ messages: [...state.messages, assistant], streamingAnswer: "" }));
          } else if (event.type === "error") {
            throw new Error(event.message);
          }
        },
        controller.signal,
      );
      await get().loadSessions();
    } catch (error) {
      if (!(error instanceof DOMException && error.name === "AbortError")) {
        set({ error: error instanceof Error ? error.message : "对话请求失败" });
      }
    } finally {
      set({ isStreaming: false, streamingAnswer: "", abortController: null });
    }
  },
  stopStreaming: () => get().abortController?.abort(),
  reset: () => {
    get().abortController?.abort();
    set({ ...initialState });
  },
}));
