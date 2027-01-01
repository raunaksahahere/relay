"use client";

import { AlertTriangle, Check, ChevronDown, Copy, type LucideIcon, RefreshCw } from "lucide-react";
import { type ComponentProps, type ReactNode, useEffect, useId, useState } from "react";
import { toast } from "sonner";

import {
  AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter,
  AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { errorMessage } from "@/lib/api";
import { label as toLabel } from "@/lib/format";
import { cn } from "@/lib/utils";

export function PageHeader({ title, description, actions }: { title: string; description?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="mb-6 flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
      <div className="min-w-0">
        <h1 className="text-xl font-semibold tracking-tight">{title}</h1>
        {description && <p className="mt-1 max-w-2xl text-sm text-muted-foreground">{description}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
  );
}

export function Card({ className, ...props }: ComponentProps<"section">) {
  return <section className={cn("min-w-0 rounded-lg border bg-card", className)} {...props} />;
}

export function CardHeader({ title, hint, actions, className }: { title: ReactNode; hint?: ReactNode; actions?: ReactNode; className?: string }) {
  return (
    <div className={cn("flex flex-wrap items-center justify-between gap-2 px-4 pt-3.5 pb-2", className)}>
      <div className="min-w-0">
        <h2 className="text-sm font-medium">{title}</h2>
        {hint && <p className="mt-0.5 text-xs text-muted-foreground">{hint}</p>}
      </div>
      {actions && <div className="flex items-center gap-1.5">{actions}</div>}
    </div>
  );
}

const TONES = {
  neutral: "text-muted-foreground border-border bg-secondary",
  good: "text-success border-success/25 bg-success/10",
  warn: "text-warning border-warning/25 bg-warning/10",
  bad: "text-destructive border-destructive/25 bg-destructive/10",
  info: "text-info border-info/25 bg-info/10",
} as const;
export type Tone = keyof typeof TONES;

export function Badge({ tone = "neutral", dot, className, children }: { tone?: Tone; dot?: boolean; className?: string; children: ReactNode }) {
  return (
    <span className={cn("inline-flex h-5 items-center gap-1.5 rounded border px-1.5 text-[11px] font-medium whitespace-nowrap", TONES[tone], className)}>
      {dot && <span className="size-1.5 rounded-full bg-current" aria-hidden />}
      {children}
    </span>
  );
}

const STATUS_TONE: Record<string, Tone> = {
  success: "good", healthy: "good", closed: "good", active: "good", resolved: "good", hit: "good", metered: "good",
  error: "bad", down: "bad", open: "bad", failed: "bad", critical: "bad", revoked: "bad", budget_rejected: "bad",
  interrupted: "warn", rate_limited: "warn", half_open: "warn", warning: "warn", acknowledged: "warn",
  unknown: "warn", estimated: "warn", retiring: "warn", expired: "warn", not_configured: "neutral",
  info: "info", running: "info", queued: "info", completed: "good", over_budget: "warn", stopped: "bad",
};

export function StatusBadge({ status, text }: { status: string; text?: string }) {
  return <Badge tone={STATUS_TONE[status] ?? "neutral"} dot>{text ?? toLabel(status)}</Badge>;
}

export function SimulatedBadge() {
  return <Badge tone="info" className="uppercase tracking-wide">Simulated</Badge>;
}

export function EmptyState({ icon: Icon, title, children, action }: { icon: LucideIcon; title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="flex flex-col items-center px-6 py-12 text-center">
      <Icon className="size-5 text-muted-foreground" aria-hidden />
      <p className="mt-3 text-sm font-medium">{title}</p>
      {children && <div className="mt-1 max-w-sm text-sm text-muted-foreground">{children}</div>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function ErrorState({ error, retry }: { error: unknown; retry?: () => void }) {
  return (
    <div role="alert" className="flex flex-col items-center px-6 py-10 text-center">
      <AlertTriangle className="size-5 text-destructive" aria-hidden />
      <p className="mt-3 text-sm font-medium">This could not be loaded</p>
      <p className="mt-1 max-w-sm text-sm text-muted-foreground">{errorMessage(error)}</p>
      {retry && (
        <Button variant="outline" size="sm" className="mt-4" onClick={retry}>
          <RefreshCw /> Try again
        </Button>
      )}
    </div>
  );
}

interface QueryLike<T> { data: T | undefined; error: unknown; isPending: boolean; refetch: () => unknown }

/** Loading, error and data states for one query, so no view forgets one. */
export function Loaded<T>({ query, skeleton, children }: { query: QueryLike<T>; skeleton?: ReactNode; children: (data: T) => ReactNode }) {
  if (query.data !== undefined) return children(query.data);
  if (query.error) return <ErrorState error={query.error} retry={() => query.refetch()} />;
  return skeleton ?? <Rows />;
}

export function Rows({ n = 5 }: { n?: number }) {
  return (
    <div className="space-y-2 p-4" role="status" aria-label="Loading">
      {Array.from({ length: n }, (_, i) => <Skeleton key={i} className="h-8 w-full" />)}
    </div>
  );
}

export async function copyText(text: string, what = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    toast.success(what);
    return true;
  } catch {
    toast.error("The browser blocked clipboard access. Select the text and copy it.");
    return false;
  }
}

export function CopyButton({ text, label = "Copy", className }: { text: string; label?: string; className?: string }) {
  const [done, setDone] = useState(false);
  useEffect(() => {
    if (!done) return;
    const timer = setTimeout(() => setDone(false), 1500);
    return () => clearTimeout(timer);
  }, [done]);
  return (
    <Button type="button" variant="ghost" size="icon-xs" aria-label={label} title={label} className={className}
      onClick={async () => setDone(await copyText(text))}>
      {done ? <Check className="text-success" /> : <Copy />}
    </Button>
  );
}

export function CodeBlock({ code, className, title }: { code: string; className?: string; title?: string }) {
  return (
    <div className={cn("overflow-hidden rounded-lg border bg-card", className)}>
      <div className="flex h-9 items-center justify-between border-b px-3">
        <span className="text-xs text-muted-foreground">{title}</span>
        <CopyButton text={code} label="Copy code" />
      </div>
      <pre className="overflow-x-auto p-3.5 font-mono text-[12.5px] leading-relaxed" tabIndex={0}><code>{code}</code></pre>
    </div>
  );
}

export function Select({ className, children, ...props }: ComponentProps<"select">) {
  return (
    <span className={cn("relative inline-flex", className)}>
      <select
        className="h-8 w-full appearance-none rounded-md border border-input bg-card pr-7 pl-2.5 text-sm outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/40 disabled:opacity-50 dark:bg-secondary"
        {...props}
      >
        {children}
      </select>
      <ChevronDown className="pointer-events-none absolute top-1/2 right-2 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden />
    </span>
  );
}

/** Label, control, hint and error, wired together for assistive technology. */
export function Field({ label, hint, error, children, className }: {
  label: ReactNode; hint?: ReactNode; error?: string; className?: string;
  children: (ids: { id: string; "aria-describedby": string | undefined; "aria-invalid": boolean }) => ReactNode;
}) {
  const id = useId();
  const note = error ?? hint;
  return (
    <div className={cn("space-y-1.5", className)}>
      <label htmlFor={id} className="block text-sm font-medium">{label}</label>
      {children({ id, "aria-describedby": note ? `${id}-note` : undefined, "aria-invalid": !!error })}
      {note && (
        <p id={`${id}-note`} className={cn("text-xs", error ? "text-destructive" : "text-muted-foreground")} role={error ? "alert" : undefined}>
          {note}
        </p>
      )}
    </div>
  );
}

export function Confirm({ open, onOpenChange, title, children, action, pending, onConfirm }: {
  open: boolean; onOpenChange: (open: boolean) => void; title: string; children: ReactNode;
  action: string; pending?: boolean; onConfirm: () => void;
}) {
  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
          <AlertDialogDescription asChild><div>{children}</div></AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <Button variant="destructive" disabled={pending} onClick={onConfirm}>{action}</Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

export function Meter({ percent, reserved = 0, className }: { percent: number; reserved?: number; className?: string }) {
  const tone = percent >= 100 ? "bg-destructive" : percent >= 80 ? "bg-warning" : "bg-primary";
  return (
    <div role="meter" aria-valuenow={Math.round(percent)} aria-valuemin={0} aria-valuemax={100} aria-label={`${percent.toFixed(1)}% used`}
      className={cn("flex h-2 gap-px overflow-hidden rounded-full bg-accent", className)}>
      <span className={tone} style={{ width: `${Math.min(100, percent - reserved)}%` }} />
      {reserved > 0 && <span className={cn(tone, "opacity-40")} style={{ width: `${Math.min(100, reserved)}%` }} />}
    </div>
  );
}

export function Definition({ items, className }: { items: [string, ReactNode][]; className?: string }) {
  return (
    <dl className={cn("grid grid-cols-[auto_minmax(35%,1fr)] gap-x-6 gap-y-2 text-sm", className)}>
      {items.map(([term, value]) => (
        <div key={term} className="contents">
          <dt className="text-muted-foreground">{term}</dt>
          <dd className="min-w-0 text-right break-words tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

/** What the model asked the application to run. Relay never runs it. */
export function ToolCalls({ calls }: { calls: { id: string; function: { name: string; arguments: string } }[] }) {
  return (
    <ul className="space-y-2" aria-label="Tool calls">
      {calls.map((c) => (
        <li key={c.id} className="rounded-md border bg-card p-2.5 font-mono text-xs">
          <p className="font-medium">{c.function.name}</p>
          <p className="mt-1 break-all whitespace-pre-wrap text-muted-foreground">{c.function.arguments}</p>
        </li>
      ))}
    </ul>
  );
}
