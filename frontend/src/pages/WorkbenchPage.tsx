import { useEffect, useState } from "react";
import { Building2, ChevronDown, LogOut, PanelRightClose, PanelRightOpen, RefreshCw } from "lucide-react";
import { ChatPanel } from "@/components/ChatPanel";
import { InspectorDrawer } from "@/components/InspectorDrawer";
import { SessionSidebar } from "@/components/SessionSidebar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useAuthStore } from "@/stores/useAuthStore";
import { useChatStore } from "@/stores/useChatStore";
import type { RetrievalMode, UserRole } from "@/types/api";

const demoCredentials = {
  advisor1: "Advisor123!",
  compliance1: "Compliance123!",
  admin1: "Admin123!",
} as const;

const roleLabels: Record<UserRole, string> = { advisor: "投顾顾问", compliance: "合规专员", admin: "管理员" };
const roleStyles: Record<UserRole, string> = { advisor: "border-teal-200 bg-teal-50 text-teal-700", compliance: "border-sky-200 bg-sky-50 text-sky-700", admin: "border-violet-200 bg-violet-50 text-violet-700" };

export function WorkbenchPage() {
  const { user, logout, switchDemoRole } = useAuthStore();
  const { loadSessions, reset, retrievalMode, setRetrievalMode, drawerOpen, setDrawer } = useChatStore();
  const [switching, setSwitching] = useState(false);

  useEffect(() => { void loadSessions(); }, [loadSessions]);

  async function switchRole(username: keyof typeof demoCredentials) {
    if (username === user?.username) return;
    setSwitching(true);
    try {
      await switchDemoRole(username, demoCredentials[username]);
      reset();
      await useChatStore.getState().loadSessions();
    } finally {
      setSwitching(false);
    }
  }

  function signOut() {
    reset();
    logout();
  }

  if (!user) return null;
  const scope = user.allowed_client_ids.length ? user.allowed_client_ids.join(" · ") : "全客户只读范围";
  return (
    <div className="flex h-screen min-h-[620px] flex-col overflow-hidden bg-slate-100">
      <header className="flex h-16 shrink-0 items-center gap-3 border-b border-slate-200 bg-white px-4 shadow-sm">
        <div className="flex min-w-0 items-center gap-3">
          <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-slate-900 text-teal-300"><Building2 className="size-5" /></span>
          <div className="hidden min-w-0 sm:block"><h1 className="truncate text-sm font-bold text-slate-900">FinAgent V2</h1><p className="truncate text-xs text-slate-400">证券两融智能业务工作台</p></div>
        </div>
        <div className="mx-2 hidden h-7 w-px bg-slate-200 lg:block" />
        <div className="hidden min-w-0 items-center gap-2 lg:flex"><span className="text-sm font-medium text-slate-700">{user.username}</span><Badge className={roleStyles[user.role]}>{roleLabels[user.role]}</Badge><Badge title={scope}>客户范围 · {scope}</Badge></div>
        <div className="ml-auto flex items-center gap-2">
          <label className="relative hidden md:block">
            <span className="sr-only">一键切换角色</span>
            {switching && <RefreshCw className="pointer-events-none absolute left-2.5 top-2.5 z-10 size-4 animate-spin text-teal-700" />}
            <select value={user.username} disabled={switching} onChange={(event) => void switchRole(event.target.value as keyof typeof demoCredentials)} className="h-9 appearance-none rounded-lg border border-slate-200 bg-white py-1 pl-8 pr-8 text-sm text-slate-700 outline-none hover:bg-slate-50 focus:border-teal-500">
              <option value="advisor1">advisor1 · 投顾</option><option value="compliance1">compliance1 · 合规</option><option value="admin1">admin1 · 管理</option>
            </select><ChevronDown className="pointer-events-none absolute right-2.5 top-2.5 size-4 text-slate-400" />
          </label>
          <div className="relative">
            <select value={retrievalMode} onChange={(event) => setRetrievalMode(event.target.value as RetrievalMode)} className="h-9 appearance-none rounded-lg border border-slate-200 bg-white py-1 pl-3 pr-8 text-sm font-medium text-slate-700 outline-none hover:bg-slate-50 focus:border-teal-500" aria-label="检索模式">
              <option value="auto">检索 · Auto</option><option value="hybrid">检索 · Hybrid</option><option value="bm25">检索 · BM25</option>
            </select><ChevronDown className="pointer-events-none absolute right-2.5 top-2.5 size-4 text-slate-400" />
          </div>
          <Button variant="ghost" size="icon" onClick={() => setDrawer(!drawerOpen)} aria-label={drawerOpen ? "关闭检查器" : "打开检查器"}>{drawerOpen ? <PanelRightClose className="size-4" /> : <PanelRightOpen className="size-4" />}</Button>
          <Button variant="ghost" size="icon" onClick={signOut} aria-label="退出登录"><LogOut className="size-4" /></Button>
        </div>
      </header>
      <main className="flex min-h-0 flex-1"><SessionSidebar /><ChatPanel />{drawerOpen && <InspectorDrawer />}</main>
    </div>
  );
}
