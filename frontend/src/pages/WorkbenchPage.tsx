import { useCallback, useEffect, useRef, useState } from "react";
import { Building2, ChevronDown, Code2, LogOut, PanelRightClose, PanelRightOpen, UserRound } from "lucide-react";
import { getWorkbenchBootstrap, listApprovals, listPolicies } from "@/api/client";
import { ChatPanel } from "@/components/ChatPanel";
import { InspectorDrawer } from "@/components/InspectorDrawer";
import { SessionSidebar } from "@/components/SessionSidebar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { ApprovalsPage } from "@/pages/ApprovalsPage";
import { AuditLogPage } from "@/pages/AuditLogPage";
import { EvalDashboardPage } from "@/pages/EvalDashboardPage";
import { MemoriesPage } from "@/pages/MemoriesPage";
import { PoliciesPage } from "@/pages/PoliciesPage";
import { PromptsPage } from "@/pages/PromptsPage";
import { TracesPage } from "@/pages/TracesPage";
import { RiskTicketsPage } from "@/pages/RiskTicketsPage";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatStore } from "@/stores/useChatStore";
import type { PolicyConfigItem, RetrievalMode, UserRole, WorkbenchBootstrapResponse } from "@/types/api";

type WorkspaceView = "chat" | "memories" | "approvals" | "audit" | "risk" | "eval" | "policies" | "traces" | "prompts";

function defaultViewForRole(role?: UserRole): WorkspaceView {
  if (role === "compliance") return "approvals";
  if (role === "admin") return "eval";
  return "chat";
}

function allowedViewsForRole(role?: UserRole): Set<WorkspaceView> {
  if (role === "advisor") return new Set(["chat", "memories", "approvals"]);
  if (role === "compliance") return new Set(["approvals", "audit", "risk", "chat", "memories", "policies"]);
  if (role === "admin") return new Set(["eval", "chat", "approvals", "audit", "risk", "memories", "policies", "traces", "prompts"]);
  return new Set(["chat"]);
}

export function WorkbenchPage() {
  const { user, logout } = useAuthStore();
  const { loadSessions, hydrateSessions, reset, retrievalMode, setRetrievalMode, drawerOpen, setDrawer } = useChatStore();
  const [activeView, setActiveView] = useState<WorkspaceView>(() => defaultViewForRole(user?.role));
  const [selectedTraceId, setSelectedTraceId] = useState<string | null>(null);
  const [tracePromptVersion, setTracePromptVersion] = useState<string>();
  const [linkedCase, setLinkedCase] = useState<{ runId: number; caseResultId: number | null }>();
  const [datasetSelected, setDatasetSelected] = useState(false);
  const [devModeEnabled, setDevModeEnabled] = useState(true);
  const [pendingCount, setPendingCount] = useState(0);
  const [policies, setPolicies] = useState<PolicyConfigItem[]>([]);
  const evalConcurrency = policies.find((item) => item.key === "eval_max_concurrency")?.value;
  const traceRetention = policies.find((item) => item.key === "trace_retention_days")?.value;
  const [bootstrapStats, setBootstrapStats] = useState<Pick<WorkbenchBootstrapResponse, "stage_timings_ms" | "runtime_stats">>();
  const initialRequest = useRef<{ key: string; promise: Promise<WorkbenchBootstrapResponse> } | null>(null);
  const workspaceKey = user ? `${user.id}:${user.role}` : null;
  const isDeveloperMode = user?.role === "admin" && devModeEnabled;
  const refreshPending = useCallback(async () => {
    try {
      setPendingCount((await listApprovals("pending")).length);
    } catch {
      setPendingCount(0);
    }
  }, []);

  useEffect(() => {
    if (!workspaceKey) {
      initialRequest.current = null;
      return;
    }
    setActiveView(defaultViewForRole(user?.role));
    if (initialRequest.current?.key !== workspaceKey) {
      if (initialRequest.current) reset();
      setPendingCount(0);
      setPolicies([]);
      setSelectedTraceId(null);
      setTracePromptVersion(undefined);
      setLinkedCase(undefined);
      setDatasetSelected(false);
      setBootstrapStats(undefined);
      initialRequest.current = { key: workspaceKey, promise: getWorkbenchBootstrap() };
    }
    let current = true;
    void initialRequest.current.promise.then((data) => {
      if (!current) return;
      void hydrateSessions(data.sessions);
      setPendingCount(data.pending_approvals_count);
      setPolicies(data.policies.items);
      setBootstrapStats(data);
    }, () => {
      if (!current) return;
      void loadSessions().catch(() => undefined);
      void refreshPending();
      if (user?.role !== "advisor") {
        void listPolicies().then((data) => { if (current) setPolicies(data.items); }, () => undefined);
      }
    });
    return () => { current = false; };
  }, [workspaceKey, user?.role, hydrateSessions, loadSessions, refreshPending, reset]);

  async function refreshPolicies() {
    const request = initialRequest.current;
    const data = await getWorkbenchBootstrap();
    if (initialRequest.current !== request) return;
    setBootstrapStats(data);
    setPolicies(data.policies.items);
    setPendingCount(data.pending_approvals_count);
  }

  function onPolicyUpdated(item: PolicyConfigItem) {
    if (initialRequest.current?.key !== workspaceKey) return;
    setPolicies((previous) => previous.map((row) => row.key === item.key && row.version <= item.version ? item : row));
  }

  useEffect(() => {
    if (user?.role !== "admin") setRetrievalMode("auto");
  }, [user?.role, setRetrievalMode]);

  useEffect(() => {
    if (user && !allowedViewsForRole(user.role).has(activeView)) {
      setActiveView(defaultViewForRole(user.role));
    }
  }, [user, activeView]);

  function signOut() {
    reset();
    logout();
  }

  function openTrace(traceId: string) {
    if (user?.role !== "admin") return;
    setSelectedTraceId(traceId);
    setTracePromptVersion(undefined);
    setActiveView("traces");
  }

  function openTracesByPromptVersion(promptVersion: string) {
    if (user?.role !== "admin") return;
    setSelectedTraceId(null);
    setTracePromptVersion(promptVersion);
    setActiveView("traces");
  }

  function openDataset() {
    setLinkedCase(undefined);
    setDatasetSelected(true);
    setActiveView("eval");
  }

  async function openTraceSession(sessionId: number, messageId: number | null) {
    setActiveView("chat");
    await useChatStore.getState().selectSession(sessionId);
    const chat = useChatStore.getState();
    if (messageId !== null && chat.activeSessionId === sessionId && chat.messages.some((message) => message.id === messageId)) {
      chat.inspectMessage(messageId, "graph");
    }
  }

  if (!user) return null;

  const portalTitle =
    user.role === "advisor"
      ? "投顾智能业务工作台"
      : user.role === "compliance"
        ? "合规风控与审计中心"
        : "研发观测与评测控制台";

  const rolePill =
    user.role === "advisor"
      ? `投资顾问 ${user.username} · 名下 syn-user-0001~0020`
      : user.role === "compliance"
        ? `合规审计员 ${user.username} · 全量风控审查`
        : `系统管理员 ${user.username} · 研发控制台`;

  const nav: Array<{ id: WorkspaceView; label: string; count?: number }> =
    user.role === "advisor"
      ? [
          { id: "chat", label: "智能对话" },
          { id: "approvals", label: "我的审批", count: pendingCount },
          { id: "memories", label: "长期记忆" },
        ]
      : user.role === "compliance"
        ? [
            { id: "approvals", label: "审批中心", count: pendingCount },
            { id: "audit", label: "业务审计日志" },
            { id: "risk", label: "风险工单" },
            { id: "chat", label: "合规对话" },
            { id: "memories", label: "长期记忆" },
          ]
        : [
            { id: "eval", label: "评测看板" },
            { id: "chat", label: "研发对话" },
            { id: "approvals", label: "审批中心", count: pendingCount },
            { id: "audit", label: "业务审计日志" },
            { id: "risk", label: "风险工单" },
            { id: "memories", label: "长期记忆" },
          ];

  if (user.role === "admin") nav.splice(1, 0, { id: "traces", label: "观测中心" }, { id: "prompts", label: "Prompt 管理" });
  if (user.role !== "advisor") nav.push({ id: "policies", label: "策略配置" });

  return (
    <div className="flex h-screen min-h-[620px] flex-col overflow-hidden bg-slate-100">
      <header className="shrink-0 border-b border-slate-200 bg-white shadow-sm">
        <div className="flex min-h-16 flex-wrap items-center gap-3 px-4 py-2">
          <div className="flex min-w-0 items-center gap-3">
            <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-slate-900 text-teal-300">
              <Building2 className="size-5" />
            </span>
            <div className="hidden min-w-0 sm:block">
              <h1 className="truncate text-sm font-bold text-slate-900">FinAgent V2</h1>
              <p className="truncate text-xs text-slate-400">{portalTitle}</p>
            </div>
          </div>

          <Badge
            className={cn(
              "hidden xl:inline-flex",
              user.role === "advisor" && "border-teal-200 bg-teal-50 text-teal-700",
              user.role === "compliance" && "border-amber-200 bg-amber-50 text-amber-800",
              user.role === "admin" && "border-violet-200 bg-violet-50 text-violet-800",
            )}
          >
            <UserRound className="mr-1.5 size-3.5" />
            {rolePill}
          </Badge>

          <nav className="order-3 flex w-full gap-1 overflow-x-auto border-t border-slate-100 pt-2 lg:order-none lg:w-auto lg:border-0 lg:pt-0">
            {nav.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  if (item.id === "eval" && activeView !== "eval") {
                    setLinkedCase(undefined);
                    setDatasetSelected(false);
                  }
                  if (item.id === "traces" && activeView !== "traces") setTracePromptVersion(undefined);
                  setActiveView(item.id);
                }}
                className={cn(
                  "inline-flex shrink-0 items-center gap-1.5 rounded-lg px-3 py-2 text-sm font-medium",
                  activeView === item.id ? "bg-slate-900 text-white" : "text-slate-600 hover:bg-slate-100",
                )}
              >
                <span>{item.label}</span>
                {item.id === "approvals" && Boolean(item.count) && (
                  <span className="inline-flex min-w-5 items-center justify-center rounded-full bg-rose-600 px-1.5 text-xs text-white">
                    {item.count}
                  </span>
                )}
              </button>
            ))}
          </nav>

          <div className="ml-auto flex items-center gap-2">
            {user.role === "admin" && (
              <button
                type="button"
                onClick={() => setDevModeEnabled((value) => !value)}
                className="hidden h-9 items-center gap-2 rounded-lg border border-violet-200 bg-violet-50 px-3 text-sm font-medium text-violet-800 md:flex"
              >
                <Code2 className="size-4" />
                {devModeEnabled ? "研发模式" : "业务视角"}
              </button>
            )}
            {user.role === "admin" && (
              <div className="relative">
                <select
                  value={retrievalMode}
                  onChange={(event) => setRetrievalMode(event.target.value as RetrievalMode)}
                  className="h-9 appearance-none rounded-lg border border-slate-200 bg-white py-1 pl-3 pr-8 text-sm font-medium text-slate-700 outline-none"
                  aria-label="检索模式"
                >
                  <option value="auto">auto</option>
                  <option value="hybrid">hybrid</option>
                  <option value="bm25">bm25</option>
                </select>
                <ChevronDown className="pointer-events-none absolute right-2.5 top-2.5 size-4 text-slate-400" />
              </div>
            )}
            {activeView === "chat" && (
              <Button
                variant="ghost"
                size="icon"
                onClick={() => setDrawer(!drawerOpen)}
                aria-label={drawerOpen ? "关闭侧边面板" : "打开侧边面板"}
              >
                {drawerOpen ? <PanelRightClose className="size-4" /> : <PanelRightOpen className="size-4" />}
              </Button>
            )}
            <Button variant="outline" size="sm" onClick={signOut} className="gap-1.5">
              <LogOut className="size-4" />
              <span>退出登录</span>
            </Button>
          </div>
        </div>
      </header>

      <main className="flex min-h-0 flex-1">
        {activeView === "chat" && (
          <>
            <SessionSidebar />
            <ChatPanel
              isDeveloperMode={isDeveloperMode}
              onNavigate={setActiveView}
              onApprovalChanged={refreshPending}
            />
            {drawerOpen && <InspectorDrawer isDeveloperMode={isDeveloperMode}
              onOpenTrace={user.role === "admin" ? openTrace : undefined} onOpenDataset={openDataset} />}
          </>
        )}
        {activeView === "approvals" && <ApprovalsPage onPendingCount={setPendingCount} />}
        {activeView === "memories" && <MemoriesPage />}
        {activeView === "audit" && user.role !== "advisor" && <AuditLogPage isDeveloperMode={isDeveloperMode} />}
        {activeView === "risk" && user.role !== "advisor" && <RiskTicketsPage />}
        {activeView === "eval" && user.role === "admin" && (
          <EvalDashboardPage defaultConcurrency={typeof evalConcurrency === "number" ? evalConcurrency : undefined}
            onOpenTrace={openTrace} linkedCase={linkedCase} datasetSelected={datasetSelected} />
        )}
        {activeView === "traces" && user.role === "admin" && (
          <TracesPage selectedTraceId={selectedTraceId} onSelectTrace={setSelectedTraceId} initialPromptVersion={tracePromptVersion}
            retentionDays={typeof traceRetention === "number" ? traceRetention : undefined}
            canOpenSession={(id) => useChatStore.getState().sessions.some((session) => session.id === id)}
            onOpenSession={(id, messageId) => void openTraceSession(id, messageId)}
            onOpenDataset={openDataset}
            onOpenEval={(runId, caseResultId) => {
              setDatasetSelected(false);
              setLinkedCase({ runId, caseResultId });
              setActiveView("eval");
            }} />
        )}
        {activeView === "prompts" && user.role === "admin" && <PromptsPage key={workspaceKey} onFilterTraces={openTracesByPromptVersion} />}
        {activeView === "policies" && user.role !== "advisor" && (
          <PoliciesPage
            key={workspaceKey}
            items={policies}
            role={user.role}
            timings={bootstrapStats?.stage_timings_ms}
            cache={bootstrapStats?.runtime_stats.cache}
            onRefresh={refreshPolicies}
            onUpdated={onPolicyUpdated}
          />
        )}
      </main>
    </div>
  );
}
