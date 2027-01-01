"use client";

import { BarChart3, Table2 } from "lucide-react";
import { type ReactNode, useState } from "react";
import { Area, Bar, BarChart, CartesianGrid, ComposedChart, Line, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import { Card, CardHeader } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/utils";

/** Color follows the provider everywhere, whatever is filtered or how it ranks. */
const PROVIDER_SLOT: Record<string, number> = {
  openai: 1, "openai-sim": 1, anthropic: 2, "anthropic-sim": 2, ollama: 3, "ollama-sim": 3,
};
export const series = (slot: number) => `var(--series-${slot})`;
export const providerColor = (slug: string | null | undefined) =>
  slug && PROVIDER_SLOT[slug] ? series(PROVIDER_SLOT[slug]) : "var(--muted-foreground)";

export interface Series<T> { key: keyof T & string; label: string; color: string }

function axisTime(t: number, bucket: number): string {
  const d = new Date(t * 1000);
  return bucket >= 14_400
    ? d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", ...(bucket >= 86_400 && { timeZone: "UTC" }) })
    : d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", ...(bucket < 60 ? { second: "2-digit" } : {}) });
}

export function Legend({ items }: { items: { label: string; color: string }[] }) {
  return (
    <ul className="flex flex-wrap gap-x-3.5 gap-y-1 px-4 pb-1 text-xs text-muted-foreground">
      {items.map((s) => (
        <li key={s.label} className="flex items-center gap-1.5">
          <span className="size-2 rounded-[2px]" style={{ background: s.color }} aria-hidden /> {s.label}
        </li>
      ))}
    </ul>
  );
}

function TooltipBox({ title, rows }: { title: string; rows: { label: string; value: string; color: string }[] }) {
  return (
    <div className="min-w-36 rounded-md border bg-popover px-2.5 py-2 text-xs shadow-lg">
      <p className="mb-1.5 text-muted-foreground">{title}</p>
      {rows.map((r) => (
        <p key={r.label} className="flex items-center gap-1.5 leading-5">
          <span className="size-2 rounded-[2px]" style={{ background: r.color }} aria-hidden />
          <span className="text-muted-foreground">{r.label}</span>
          <span className="ml-auto pl-4 font-medium tabular-nums">{r.value}</span>
        </p>
      ))}
    </div>
  );
}

/** Card with a chart, its legend and a table view of the same numbers. */
function ChartCard({ title, hint, legend, table, children, loading, empty, className }: {
  title: string; hint?: ReactNode; legend?: ReactNode; table: ReactNode; children: ReactNode;
  loading: boolean; empty: boolean; className?: string;
}) {
  const [asTable, setAsTable] = useState(false);
  return (
    <Card className={cn("flex min-w-0 flex-col", className)}>
      <CardHeader title={title} hint={hint} actions={
        <Button variant="ghost" size="icon-xs" aria-pressed={asTable} disabled={loading || empty}
          aria-label={asTable ? `Show ${title} as a chart` : `Show ${title} as a table`} title={asTable ? "Chart" : "Table"}
          onClick={() => setAsTable(!asTable)}>
          {asTable ? <BarChart3 /> : <Table2 />}
        </Button>
      } />
      {loading ? <Skeleton className="mx-4 mb-4 h-52" /> : empty ? (
        <p className="flex h-56 items-center justify-center px-4 text-sm text-muted-foreground">No data in this period</p>
      ) : asTable ? (
        <div className="max-h-60 overflow-auto px-4 pb-4 text-xs" tabIndex={0} role="region" aria-label="Chart data">{table}</div>
      ) : (<>{legend}{children}</>)}
    </Card>
  );
}

const AXIS = { tick: { fontSize: 11, fill: "var(--muted-foreground)" }, tickLine: false, axisLine: false } as const;

export function TimeChart<T extends { t: number }>({ title, hint, data, series: lines, kind, format, bucket, className }: {
  title: string; hint?: ReactNode; data: T[] | undefined; series: Series<T>[]; kind: "line" | "stack" | "area";
  format: (value: number) => string; bucket: number; className?: string;
}) {
  const value = (row: T, key: keyof T) => row[key] as number | null;
  const empty = !!data && !data.some((row) => lines.some((s) => value(row, s.key)));
  // A bucket of a day is a day in UTC and has no time of its own.
  const time = (t: number) => new Date(t * 1000).toLocaleString("en-GB", bucket >= 86_400
    ? { day: "2-digit", month: "short", timeZone: "UTC" }
    : { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  return (
    <ChartCard title={title} hint={hint} loading={!data} empty={empty} className={className}
      legend={lines.length > 1 && <Legend items={lines} />}
      table={
        <table className="w-full tabular-nums">
          <thead className="sticky top-0 bg-card text-left text-muted-foreground">
            <tr><th className="py-1 font-medium">Time</th>{lines.map((s) => <th key={s.key} className="py-1 text-right font-medium">{s.label}</th>)}</tr>
          </thead>
          <tbody>
            {data?.filter((row) => lines.some((s) => value(row, s.key))).map((row) => (
              <tr key={row.t} className="border-t">
                <td className="py-1">{time(row.t)}</td>
                {lines.map((s) => <td key={s.key} className="py-1 text-right">{value(row, s.key) == null ? "–" : format(value(row, s.key)!)}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      }>
      <div className="h-56 px-2 pb-2" role="img" aria-label={`${title}. Use the table button for the values.`}>
        <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 400, height: 220 }}>
          <ComposedChart data={data} margin={{ top: 8, right: 12, bottom: 0, left: 4 }} barCategoryGap={1}>
            <CartesianGrid vertical={false} stroke="var(--grid)" />
            <XAxis dataKey="t" {...AXIS} minTickGap={48} tickFormatter={(t: number) => axisTime(t, bucket)} />
            <YAxis {...AXIS} width={58} tickFormatter={format} tickCount={5} />
            <Tooltip isAnimationActive={false} cursor={kind === "stack" ? { fill: "var(--accent)" } : { stroke: "var(--input)" }}
              content={({ active, payload }) => {
                const row = payload?.[0]?.payload as T | undefined;
                if (!active || !row) return null;
                return <TooltipBox title={time(row.t)} rows={lines.map((s) => ({ label: s.label, color: s.color, value: value(row, s.key) == null ? "–" : format(value(row, s.key)!) }))} />;
              }} />
            {lines.map((s, i) => kind === "stack" ? (
              <Bar key={s.key} dataKey={(row: T) => value(row, s.key)} name={s.label} stackId="a" fill={s.color} maxBarSize={24} isAnimationActive={false}
                stroke="var(--card)" strokeWidth={lines.length > 1 ? 1 : 0} radius={i === lines.length - 1 ? [3, 3, 0, 0] : 0} />
            ) : kind === "area" ? (
              <Area key={s.key} dataKey={(row: T) => value(row, s.key)} name={s.label} stroke={s.color} fill={s.color} fillOpacity={0.1} strokeWidth={2} dot={false} isAnimationActive={false} activeDot={{ r: 4, stroke: "var(--card)", strokeWidth: 2 }} />
            ) : (
              // Sparse traffic leaves gaps; dots keep isolated points visible.
              <Line key={s.key} dataKey={(row: T) => value(row, s.key)} name={s.label} stroke={s.color} strokeWidth={2} connectNulls dot={false} isAnimationActive={false} activeDot={{ r: 4, stroke: "var(--card)", strokeWidth: 2 }} />
            ))}
          </ComposedChart>
        </ResponsiveContainer>
      </div>
    </ChartCard>
  );
}

export interface BarRow { label: string; value: number; color?: string; note?: string }

/** Horizontal bars with the value at the tip. Text, not color, carries identity. */
export function BarList({ title, hint, rows, format, className }: {
  title: string; hint?: ReactNode; rows: BarRow[] | undefined; format: (value: number) => string; className?: string;
}) {
  const shown = rows?.slice(0, 8);
  const max = Math.max(...(rows ?? []).map((r) => r.value), 0);
  return (
    <ChartCard title={title} hint={hint} loading={!rows} empty={!!rows && max === 0} className={className}
      table={
        <table className="w-full tabular-nums">
          <tbody>{rows?.map((r) => <tr key={r.label} className="border-t first:border-0"><td className="py-1">{r.label}</td><td className="py-1 text-right">{format(r.value)}</td><td className="py-1 pl-4 text-right text-muted-foreground">{r.note}</td></tr>)}</tbody>
        </table>
      }>
      <ul className="space-y-2.5 px-4 pt-1 pb-4">
        {shown?.map((r) => (
          <li key={r.label} title={r.note}>
            <div className="mb-1 flex justify-between gap-3 text-xs">
              <span className="truncate">{r.label}</span>
              <span className="tabular-nums">{format(r.value)}{r.note && <span className="ml-1.5 text-muted-foreground">{r.note}</span>}</span>
            </div>
            <div className="h-1.5 rounded-r-[3px] bg-accent">
              <div className="h-full rounded-r-[3px]" style={{ width: `${Math.max(r.value > 0 ? 0.8 : 0, (r.value / max) * 100)}%`, background: r.color ?? series(1) }} />
            </div>
          </li>
        ))}
        {rows && rows.length > 8 && <li className="text-xs text-muted-foreground">{rows.length - 8} more in the table view</li>}
      </ul>
    </ChartCard>
  );
}

export function SmallBars({ data, format, name, limit, limitLabel }: {
  data: { label: string; value: number }[]; format: (value: number) => string; name: string; limit?: number; limitLabel?: string;
}) {
  return (
    <div className="h-40" role="img" aria-label={`${name}: ${data.map((d) => `${d.label} ${format(d.value)}`).join(", ")}${limit ? `; ${limitLabel} ${format(limit)}` : ""}`}>
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 400, height: 160 }}>
        <BarChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid vertical={false} stroke="var(--grid)" />
          <XAxis dataKey="label" {...AXIS} minTickGap={24} />
          <YAxis {...AXIS} width={58} tickFormatter={format} tickCount={4} />
          <Tooltip isAnimationActive={false} cursor={{ fill: "var(--accent)" }} content={({ active, payload }) => {
            const row = payload?.[0]?.payload as { label: string; value: number } | undefined;
            return active && row ? <TooltipBox title={row.label} rows={[{ label: name, value: format(row.value), color: series(1) }, ...(limit ? [{ label: limitLabel ?? "Limit", value: format(limit), color: "var(--muted-foreground)" }] : [])]} /> : null;
          }} />
          <Bar dataKey="value" fill={series(1)} maxBarSize={24} radius={[3, 3, 0, 0]} isAnimationActive={false} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
