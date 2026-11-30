import { useState, type FormEvent } from "react";
import { BarChart3, Building2, CheckCircle2, LockKeyhole, ShieldCheck, Users } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { useAuthStore } from "@/stores/useAuthStore";

const accounts = [
  { username: "advisor1", password: "Advisor123!", role: "投顾顾问", icon: BarChart3, scope: "仅可访问已授权客户 · syn-user-0001", tone: "teal" },
  { username: "compliance1", password: "Compliance123!", role: "合规专员", icon: ShieldCheck, scope: "全客户只读复核 · 可查看审计日志", tone: "sky" },
  { username: "admin1", password: "Admin123!", role: "系统管理员", icon: Users, scope: "全域管理权限 · 完整策略审计", tone: "violet" },
] as const;

export function LoginPage() {
  const login = useAuthStore((state) => state.login);
  const [username, setUsername] = useState("advisor1");
  const [password, setPassword] = useState("Advisor123!");
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function authenticate(user: string, pass: string) {
    setPending(user);
    setError(null);
    try {
      await login(user, pass);
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败，请检查账号与密码");
    } finally {
      setPending(null);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void authenticate(username.trim(), password);
  }

  return (
    <main className="relative flex min-h-screen items-center justify-center overflow-hidden bg-slate-950 px-5 py-10">
      <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_15%_20%,rgba(13,148,136,0.18),transparent_32%),radial-gradient(circle_at_85%_80%,rgba(14,116,144,0.14),transparent_30%)]" />
      <div className="relative grid w-full max-w-6xl gap-10 lg:grid-cols-[1.05fr_0.95fr]">
        <section className="flex flex-col justify-center text-white">
          <div className="mb-8 flex size-14 items-center justify-center rounded-2xl border border-teal-400/30 bg-teal-400/10 shadow-2xl shadow-teal-950">
            <Building2 className="size-7 text-teal-300" />
          </div>
          <p className="mb-3 text-sm font-semibold tracking-[0.18em] text-teal-300">FINAGENT V2</p>
          <h1 className="max-w-xl text-4xl font-semibold leading-tight tracking-tight sm:text-5xl">证券两融智能业务工作台</h1>
          <p className="mt-6 max-w-lg text-base leading-8 text-slate-300">面向投顾、合规与管理岗位的证据驱动型智能分析平台。权限前置校验、全链路执行观测、结论可追溯。</p>
          <div className="mt-9 grid max-w-lg gap-3 text-sm text-slate-300 sm:grid-cols-3">
            {["RBAC 权限隔离", "证据引用溯源", "全链路审计"].map((item) => (
              <div key={item} className="flex items-center gap-2"><CheckCircle2 className="size-4 text-teal-400" />{item}</div>
            ))}
          </div>
        </section>

        <Card className="border-white/10 bg-white shadow-2xl shadow-black/30">
          <CardContent className="p-6 sm:p-8">
            <div className="mb-6">
              <div className="mb-2 flex items-center gap-2 text-slate-900"><LockKeyhole className="size-5 text-teal-700" /><h2 className="text-xl font-semibold">登录工作台</h2></div>
              <p className="text-sm text-slate-500">使用业务账号，或选择演示角色快速进入。</p>
            </div>
            <form onSubmit={submit} className="space-y-4">
              <label className="block text-sm font-medium text-slate-700">用户名<Input className="mt-1.5" autoComplete="username" value={username} onChange={(event) => setUsername(event.target.value)} /></label>
              <label className="block text-sm font-medium text-slate-700">密码<Input className="mt-1.5" type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} /></label>
              {error && <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
              <Button className="w-full" type="submit" disabled={!username || !password || pending !== null}>{pending === username ? "正在验证…" : "安全登录"}</Button>
            </form>

            <div className="my-6 flex items-center gap-3 text-xs text-slate-400"><span className="h-px flex-1 bg-slate-200" />一键演示账号<span className="h-px flex-1 bg-slate-200" /></div>
            <div className="space-y-2.5">
              {accounts.map(({ username: user, password: pass, role, icon: Icon, scope, tone }) => (
                <button
                  key={user}
                  type="button"
                  disabled={pending !== null}
                  onClick={() => void authenticate(user, pass)}
                  className="group flex w-full items-center gap-3 rounded-xl border border-slate-200 p-3 text-left transition hover:border-teal-300 hover:bg-teal-50/50 disabled:opacity-50"
                >
                  <span className={`flex size-10 items-center justify-center rounded-lg ${tone === "teal" ? "bg-teal-50 text-teal-700" : tone === "sky" ? "bg-sky-50 text-sky-700" : "bg-violet-50 text-violet-700"}`}><Icon className="size-5" /></span>
                  <span className="min-w-0 flex-1"><span className="flex items-center gap-2 text-sm font-semibold text-slate-800">{role}<span className="font-mono text-xs font-normal text-slate-400">{user}</span></span><span className="mt-0.5 block truncate text-xs text-slate-500">{scope}</span></span>
                </button>
              ))}
            </div>
          </CardContent>
        </Card>
      </div>
    </main>
  );
}
