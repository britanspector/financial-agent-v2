import { MessageSquareText, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/useChatStore";

export function SessionSidebar() {
  const { sessions, activeSessionId, createSession, selectSession, deleteSession, isStreaming } = useChatStore();
  return (
    <aside className="flex min-h-0 w-[260px] shrink-0 flex-col border-r border-slate-200 bg-slate-50/80">
      <div className="border-b border-slate-200 p-3">
        <Button className="w-full" onClick={() => void createSession()} disabled={isStreaming}><Plus className="size-4" />新建会话</Button>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto p-2">
        <p className="px-2 pb-2 pt-1 text-xs font-semibold uppercase tracking-wider text-slate-400">历史会话</p>
        {sessions.length === 0 && <div className="px-3 py-10 text-center text-sm text-slate-400"><MessageSquareText className="mx-auto mb-2 size-6" />暂无会话</div>}
        <div className="space-y-1">
          {sessions.map((session) => (
            <div key={session.id} className="group relative">
              <button
                type="button"
                onClick={() => void selectSession(session.id)}
                className={cn("w-full rounded-lg px-3 py-2.5 pr-9 text-left transition", activeSessionId === session.id ? "bg-white text-teal-800 shadow-sm ring-1 ring-slate-200" : "text-slate-600 hover:bg-white hover:text-slate-900")}
              >
                <span className="block truncate text-sm font-medium">{session.title}</span>
                <span className="mt-1 block text-xs text-slate-400">{new Date(session.updated_at).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })}</span>
              </button>
              <button
                type="button"
                aria-label={`删除会话 ${session.title}`}
                onClick={(event) => { event.stopPropagation(); void deleteSession(session.id); }}
                className="absolute right-2 top-3 flex size-7 items-center justify-center rounded-md text-slate-400 opacity-0 transition hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100 focus:opacity-100"
              ><Trash2 className="size-3.5" /></button>
            </div>
          ))}
        </div>
      </div>
    </aside>
  );
}
