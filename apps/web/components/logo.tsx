import { cn } from "@/lib/utils";

/** One signal, two paths: the live route and the standby. */
export function Mark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 24 24" fill="none" aria-hidden className={cn("size-5", className)}>
      <path d="M2.5 12H8l5.5-6h5" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="text-primary" />
      <path d="M10.4 14.4 13.5 18h8" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="text-muted-foreground/60" />
      <circle cx="20" cy="6" r="2.1" fill="currentColor" className="text-primary" />
    </svg>
  );
}

export function Logo({ className }: { className?: string }) {
  return (
    <span className={cn("inline-flex items-center gap-2 text-[15px] font-semibold tracking-tight", className)}>
      <Mark />
      Relay
    </span>
  );
}
