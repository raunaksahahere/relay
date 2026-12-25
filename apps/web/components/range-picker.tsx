"use client";

import { CalendarRange } from "lucide-react";
import { useState } from "react";

import { Field } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { RANGES, type useRange } from "@/hooks/use-range";
import { cn } from "@/lib/utils";

/** datetime-local wants local time without a zone. */
const toLocal = (d: Date) => new Date(d.getTime() - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);

export function RangePicker({ value }: { value: ReturnType<typeof useRange> }) {
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const invalid = !!from && !!to && new Date(from) >= new Date(to);
  const custom = value.range === "custom" && value.start && value.end;
  const short = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  return (
    <>
      <div role="group" aria-label="Date range" className="flex rounded-md border bg-card p-0.5">
        {RANGES.map((r) => (
          <button key={r.key} type="button" aria-pressed={value.range === r.key} onClick={() => value.setRange(r.key)}
            className={cn("h-7 rounded px-2.5 text-xs font-medium text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", value.range === r.key && "bg-accent text-foreground")}>
            {r.label}
          </button>
        ))}
        <button type="button" aria-pressed={!!custom} aria-label="Custom range"
          onClick={() => {
            setFrom(toLocal(custom ? new Date(value.start!) : new Date(Date.now() - 86_400_000 * 3)));
            setTo(toLocal(custom ? new Date(value.end!) : new Date()));
            setOpen(true);
          }}
          className={cn("flex h-7 items-center gap-1.5 rounded px-2 text-xs font-medium text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", custom && "bg-accent text-foreground")}>
          <CalendarRange className="size-3.5" aria-hidden />
          {custom && `${short(value.start!)} – ${short(value.end!)}`}
        </button>
      </div>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>Custom range</DialogTitle>
            <DialogDescription>Times are in your local time zone.</DialogDescription>
          </DialogHeader>
          <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); value.setRange("custom", new Date(from), new Date(to)); setOpen(false); }}>
            <Field label="From">{(p) => <Input {...p} type="datetime-local" required value={from} onChange={(e) => setFrom(e.target.value)} />}</Field>
            <Field label="To" error={invalid ? "The end must be after the start" : undefined}>
              {(p) => <Input {...p} type="datetime-local" required value={to} onChange={(e) => setTo(e.target.value)} />}
            </Field>
            <DialogFooter><Button type="submit" disabled={invalid}>Apply</Button></DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </>
  );
}
