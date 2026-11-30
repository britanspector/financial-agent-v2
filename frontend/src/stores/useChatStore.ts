import { create } from "zustand";
import { apiFetch } from "@/api/client";
import { streamChat } from "@/api/sse";
import type { ChatMessage, EvidenceMap, PendingApprovalPayload, RetrievalMode, Session, TraceNode } from "@/types/api";

export type DrawerTab = "evidence" | "graph" | "budget";
export interface LiveNode extends TraceNode { status: "running" | "done" | "error" }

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
  refreshActiveSession: () => Promise<void>;
  deleteSession: (id: number) => Promise<void>;
  setRetrievalMode: (mode: RetrievalMode) => void;
  setDrawer: (open: boolean, tab?: DrawerTab) => void;
  inspectMessage: (messageId: number, tab?: DrawerTab, evidenceId?: string | null) => void;
  sendMessage: (message: string) => Promise<void>;
  stopStreaming: () => void;
  reset: () => void;
}

const initialState = {
  sessions: [] as Session[], activeSessionId: null as number | null, messages: [] as ChatMessage[], retrievalMode: "auto" as RetrievalMode,
  isStreaming: false, streamingAnswer: "", liveNodes: [] as LiveNode[], abortController: null as AbortController | null,
  drawerOpen: true, drawerTab: "evidence" as DrawerTab, selectedMessageId: null as number | null,
  activeEvidenceId: null as string | null, error: null as string | null,
};

async function fetchMessages(id: number) { return apiFetch<ChatMessage[]>(`/api/sessions/${id}/messages`); }

export const useChatStore = create<ChatState>((set, get) => ({
  ...initialState,
  loadSessions: async () => set({ sessions: await apiFetch<Session[]>("/api/sessions") }),
  createSession: async () => {
    if (get().isStreaming) get().stopStreaming();
    const session = await apiFetch<Session>("/api/sessions", { method: "POST", body: JSON.stringify({ title: "新建会话" }) });
    set((state) => ({ sessions: [session, ...state.sessions], activeSessionId: session.id, messages: [], selectedMessageId: null, activeEvidenceId: null, error: null }));
  },
  selectSession: async (id) => {
    if (get().isStreaming) get().stopStreaming();
    set({ activeSessionId: id, messages: [], selectedMessageId: null, activeEvidenceId: null, error: null });
    try {
      const messages = await fetchMessages(id);
      if (get().activeSessionId === id) set({ messages });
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
  sendMessage: async (rawMessage) => {
    const message = rawMessage.trim();
    if (!message || get().isStreaming) return;
    const controller = new AbortController();
    const submittedSessionId = get().activeSessionId;
    const userMessage: ChatMessage = { id: -Date.now(), role: "user", content: message, metadata_json: {}, created_at: new Date().toISOString() };
    let evidence: EvidenceMap = {};
    let pendingApproval: PendingApprovalPayload | null = null;
    set((state) => ({ messages: [...state.messages, userMessage], isStreaming: true, streamingAnswer: "", liveNodes: [], abortController: controller, error: null }));
    try {
      await streamChat({ session_id: submittedSessionId, message, retrieval_mode: get().retrievalMode }, async (event) => {
        if (event.type === "session_info") set({ activeSessionId: event.session_id });
        else if (event.type === "node_start") set((state) => ({ liveNodes: [...state.liveNodes, { node: event.node, status: "running" }] }));
        else if (event.type === "node_end") set((state) => {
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
        else if (event.type === "token") set((state) => ({ streamingAnswer: state.streamingAnswer + event.delta }));
        else if (event.type === "evidence") evidence = event.evidence;
        else if (event.type === "approval_required") {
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
                ...(get().liveNodes.some((node) => node.node === "human_approval")
                  ? []
                  : [{ node: "human_approval" }]),
              ],
            },
            created_at: new Date().toISOString(),
          };
          set((state) => ({ messages: [...state.messages, assistant], streamingAnswer: "" }));
        } else if (event.type === "done" && event.status === "pending_approval") {
          set((state) => ({ messages: state.messages.map((item) => item.id === event.message_id ? {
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
          } : item) }));
        } else if (event.type === "done" && !pendingApproval) {
          const assistant: ChatMessage = {
            id: event.message_id, role: "assistant", content: event.answer ?? get().streamingAnswer,
            metadata_json: {
              status: "completed",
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
          set((state) => ({ messages: [...state.messages, assistant], streamingAnswer: "" }));
        } else if (event.type === "error") throw new Error(event.message);
      }, controller.signal);
      await get().loadSessions();
    } catch (error) {
      if (!(error instanceof DOMException && error.name === "AbortError")) set({ error: error instanceof Error ? error.message : "对话请求失败" });
    } finally { set({ isStreaming: false, streamingAnswer: "", abortController: null }); }
  },
  stopStreaming: () => get().abortController?.abort(),
  reset: () => { get().abortController?.abort(); set({ ...initialState }); },
}));
