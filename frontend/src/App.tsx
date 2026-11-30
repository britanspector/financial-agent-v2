import { useEffect } from "react";
import { LoginPage } from "@/pages/LoginPage";
import { WorkbenchPage } from "@/pages/WorkbenchPage";
import { useAuthStore } from "@/stores/useAuthStore";

export default function App() {
  const { token, user, isReady, refreshMe, markReady } = useAuthStore();
  useEffect(() => {
    if (token) void refreshMe().catch(() => undefined);
    else markReady();
  }, [token, refreshMe, markReady]);

  if (!isReady) return <div className="flex min-h-screen items-center justify-center bg-slate-950 text-sm text-slate-300">正在建立安全会话…</div>;
  return token && user ? <WorkbenchPage /> : <LoginPage />;
}
