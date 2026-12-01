import { useCallback, useEffect, useState } from "react";
import { Building2, ChevronDown, Code2, LogOut, PanelRightClose, PanelRightOpen, RefreshCw } from "lucide-react";
import { listApprovals } from "@/api/client";
import { ChatPanel } from "@/components/ChatPanel";
import { InspectorDrawer } from "@/components/InspectorDrawer";
import { SessionSidebar } from "@/components/SessionSidebar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { ApprovalsPage } from "@/pages/ApprovalsPage";
import { AuditLogPage } from "@/pages/AuditLogPage";
import { RiskTicketsPage } from "@/pages/RiskTicketsPage";
import { MemoriesPage } from "@/pages/MemoriesPage";
import { EvalDashboardPage } from "@/pages/EvalDashboardPage";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatStore } from "@/stores/useChatStore";
import type { RetrievalMode } from "@/types/api";

type WorkspaceView = "chat" | "memories" | "approvals" | "audit" | "risk" | "eval";
const demoCredentials = { advisor1: "Advisor123!", compliance1: "Compliance123!", admin1: "Admin123!" } as const;

export function WorkbenchPage() {
  const { user, logout, switchDemoRole } = useAuthStore();
  const { loadSessions, reset, retrievalMode, setRetrievalMode, drawerOpen, setDrawer } = useChatStore();
  const [activeView, setActiveView] = useState<WorkspaceView>("chat");
  const [devModeEnabled, setDevModeEnabled] = useState(true);
  const [pendingCount, setPendingCount] = useState(0);
  const [switching, setSwitching] = useState(false);
  const isDeveloperMode = user?.role === "admin" && devModeEnabled;
  const refreshPending = useCallback(async () => { try { setPendingCount((await listApprovals("pending")).length); } catch { setPendingCount(0); } }, []);

  useEffect(() => { void loadSessions(); void refreshPending(); }, [loadSessions, refreshPending, user?.id]);
  useEffect(() => { if (user?.role !== "admin") setRetrievalMode("auto"); }, [user?.role, setRetrievalMode]);
  useEffect(() => { if (user?.role === "advisor" && (activeView === "audit" || activeView === "eval")) setActiveView("chat"); }, [user?.role, activeView]);

  async function switchRole(username: keyof typeof demoCredentials, keepView = false) {
    if (username === user?.username) return;
    setSwitching(true);
    try {
      await switchDemoRole(username, demoCredentials[username]);
      reset();
      if (!keepView) setActiveView("chat");
      await useChatStore.getState().loadSessions();
      await refreshPending();
    } finally { setSwitching(false); }
  }

  function signOut() { reset(); logout(); }
  if (!user) return null;
  const rolePill = user.role === "advisor" ? "投资顾问 · 名下 syn-user-0001~0020" : user.role === "compliance" ? "合规审计员 · 全业务审查" : "系统管理员 / 开发者";
  const nav: Array<{ id: WorkspaceView; label: string; count?: number }> = user.role === "advisor"
    ? [{ id: "chat", label: "智能对话" }, { id: "memories", label: "长期记忆" }, { id: "approvals", label: "我的审批" }]
    : [{ id: "chat", label: "智能对话" }, { id: "memories", label: "长期记忆" }, { id: "approvals", label: "审批中心", count: pendingCount }, { id: "audit", label: "业务审计日志" }, { id: "risk", label: "风险工单" }, { id: "eval", label: "评测看板" }];

  return <div className="flex h-screen min-h-[620px] flex-col overflow-hidden bg-slate-100">
    <header className="shrink-0 border-b border-slate-200 bg-white shadow-sm"><div className="flex min-h-16 flex-wrap items-center gap-3 px-4 py-2">
      <div className="flex min-w-0 items-center gap-3"><span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-slate-900 text-teal-300"><Building2 className="size-5" /></span><div className="hidden min-w-0 sm:block"><h1 className="truncate text-sm font-bold text-slate-900">FinAgent V2</h1><p className="truncate text-xs text-slate-400">证券两融智能业务工作台</p></div></div>
      <Badge className="hidden border-teal-200 bg-teal-50 text-teal-700 xl:inline-flex">{rolePill}</Badge>
      <nav className="order-3 flex w-full gap-1 overflow-x-auto border-t border-slate-100 pt-2 lg:order-none lg:w-auto lg:border-0 lg:pt-0">{nav.map((item) => <button key={item.id} type="button" onClick={() => setActiveView(item.id)} className={cn("inline-flex shrink-0 items-center gap-1.5 rounded-lg px-3 py-2 text-sm font-medium", activeView === item.id ? "bg-slate-900 text-white" : "text-slate-600 hover:bg-slate-100")}><span>{item.label}</span>{item.id === "approvals" && Boolean(item.count) && <span className="inline-flex min-w-5 items-center justify-center rounded-full bg-rose-600 px-1.5 text-xs text-white">{item.count}</span>}</button>)}</nav>
      <div className="ml-auto flex items-center gap-2">
        {user.role === "admin" && <button type="button" onClick={() => setDevModeEnabled((value) => !value)} className="hidden h-9 items-center gap-2 rounded-lg border border-violet-200 bg-violet-50 px-3 text-sm font-medium text-violet-800 md:flex"><Code2 className="size-4" />{devModeEnabled ? "研发模式" : "业务视角"}</button>}
        <label className="relative hidden md:block"><span className="sr-only">一键切换演示角色</span>{switching && <RefreshCw className="pointer-events-none absolute left-2.5 top-2.5 z-10 size-4 animate-spin text-teal-700" />}<select value={user.username} disabled={switching} onChange={(event) => void switchRole(event.target.value as keyof typeof demoCredentials)} className="h-9 appearance-none rounded-lg border border-slate-200 bg-white py-1 pl-8 pr-8 text-sm text-slate-700 outline-none hover:bg-slate-50"><option value="advisor1">advisor1 · 投资顾问</option><option value="compliance1">compliance1 · 合规审计员</option><option value="admin1">admin1 · 管理员</option></select><ChevronDown className="pointer-events-none absolute right-2.5 top-2.5 size-4 text-slate-400" /></label>
        {user.role === "admin" && <div className="relative"><select value={retrievalMode} onChange={(event) => setRetrievalMode(event.target.value as RetrievalMode)} className="h-9 appearance-none rounded-lg border border-slate-200 bg-white py-1 pl-3 pr-8 text-sm font-medium text-slate-700 outline-none" aria-label="检索模式"><option value="auto">auto</option><option value="hybrid">hybrid</option><option value="bm25">bm25</option></select><ChevronDown className="pointer-events-none absolute right-2.5 top-2.5 size-4 text-slate-400" /></div>}
        {activeView === "chat" && <Button variant="ghost" size="icon" onClick={() => setDrawer(!drawerOpen)} aria-label={drawerOpen ? "关闭证据面板" : "打开证据面板"}>{drawerOpen ? <PanelRightClose className="size-4" /> : <PanelRightOpen className="size-4" />}</Button>}
        <Button variant="ghost" size="icon" onClick={signOut} aria-label="退出登录"><LogOut className="size-4" /></Button>
      </div>
    </div></header>
    <main className="flex min-h-0 flex-1">
      {activeView === "chat" && <><SessionSidebar /><ChatPanel isDeveloperMode={isDeveloperMode} onNavigate={setActiveView} onSwitchToCompliance={() => switchRole("compliance1", true)} onApprovalChanged={refreshPending} />{drawerOpen && <InspectorDrawer isDeveloperMode={isDeveloperMode} />}</>}
      {activeView === "approvals" && <ApprovalsPage onPendingCount={setPendingCount} onSwitchToAdvisor={async (sessionId) => { await switchRole("advisor1", true); setActiveView("chat"); if (sessionId !== null) await useChatStore.getState().selectSession(sessionId); }} />}
      {activeView === "memories" && <MemoriesPage />}
      {activeView === "audit" && user.role !== "advisor" && <AuditLogPage isDeveloperMode={isDeveloperMode} />}
      {activeView === "risk" && <RiskTicketsPage />}
      {activeView === "eval" && user.role !== "advisor" && <EvalDashboardPage />}
    </main>
  </div>;
}
