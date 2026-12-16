import { useEffect, useId, useRef, type ReactNode } from "react";
import { X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export function ModalDialog({ title, subtitle, onClose, className, children }: {
  title: string;
  subtitle?: string;
  onClose: () => void;
  className?: string;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);

  return <dialog ref={dialog} aria-labelledby={titleId}
    className={cn("fixed inset-0 m-auto max-h-[92dvh] w-[calc(100%-2rem)] max-w-3xl overflow-y-auto rounded-2xl border border-slate-200 bg-white text-slate-900 shadow-xl backdrop:bg-slate-950/40", className)}
    onCancel={(event) => { event.preventDefault(); onClose(); }}>
    <header className="sticky top-0 z-10 flex items-start justify-between gap-4 border-b border-slate-200 bg-white px-5 py-4">
      <div className="min-w-0">
        <h2 id={titleId} className="text-lg font-semibold">{title}</h2>
        {subtitle && <p className="mt-1 break-all text-sm text-slate-500">{subtitle}</p>}
      </div>
      <Button size="icon" variant="ghost" aria-label="关闭" onClick={onClose}><X className="size-4" /></Button>
    </header>
    {children}
  </dialog>;
}
