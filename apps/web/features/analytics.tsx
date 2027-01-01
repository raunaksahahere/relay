"use client";

import { useQuery } from "@tanstack/react-query";
import { usePathname, useRouter, useSearchParams } from "next/navigation";

import { BarList, providerColor, series, TimeChart } from "@/components/charts";
import { Card, CardHeader, Definition, ErrorState, Loaded, PageHeader } from "@/components/common";
import { RangePicker } from "@/components/range-picker";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Costs } from "@/features/costs";
import { Deployments } from "@/features/deployments";
import { LATENCY, StatGrid, useAnalytics } from "@/features/overview";
import { endpointText } from "@/features/trace";
import { useRange } from "@/hooks/use-range";
import { api } from "@/lib/api";
import { count, duration, label, money, percent } from "@/lib/format";

export function AnalyticsPage() {
  const range = useRange("7d");
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const show = (view: string) => {
    const next = new URLSearchParams(window.location.search);
    next.set("view", view);
    router.replace(`${pathname}?${next}`, { scroll: false });
  };
  return (
    <>
      <PageHeader title="Analytics" description="Spending comes from the usage ledger, which records every charge once." actions={<RangePicker value={range} />} />
      <Tabs value={params.get("view") ?? "traffic"} onValueChange={show}>
        <TabsList><TabsTrigger value="traffic">Traffic</TabsTrigger><TabsTrigger value="costs">Costs</TabsTrigger></TabsList>
        <TabsContent value="traffic" className="pt-2"><Traffic range={range} /></TabsContent>
        <TabsContent value="costs" className="pt-2"><Costs key={range.query} range={range.query} /></TabsContent>
      </Tabs>
    </>
  );
}

function Traffic({ range }: { range: ReturnType<typeof useRange> }) {
  const { overview, points, breakdown } = useAnalytics(range);
  const teams = useQuery({
    queryKey: ["analytics-teams", range.query],
    queryFn: ({ signal }) => api<{ id: string; name: string; cost_micro: number; tokens: number }[]>(`/analytics/teams?${range.query}`, { signal }),
  });
  const bucket = overview.data?.window.bucket_seconds ?? 14_400;
  const b = breakdown.data;
  const o = overview.data;
  const failed = overview.error ?? points.error ?? breakdown.error;
  const rate = (p: { failed: number; attempts: number }) => (p.attempts ? p.failed / p.attempts : 0);
  const errorPoints = points.data?.map((p) => ({ t: p.t, error_rate: p.success + p.failed ? p.failed / (p.success + p.failed) : null }));
  return (
    <>
      {failed && !(o && points.data && b) ? <Card><ErrorState error={failed} retry={() => { overview.refetch(); points.refetch(); breakdown.refetch(); }} /></Card> : (
        <div className="space-y-4">
          <StatGrid data={o} />
          <div className="grid gap-4 lg:grid-cols-2">
            <TimeChart title="Spending over time" data={points.data} series={[{ key: "cost_micro", label: "Cost", color: series(1) }]} kind="stack" format={money} bucket={bucket} />
            <TimeChart title="Tokens" data={points.data} series={[{ key: "input_tokens", label: "Input", color: series(1) }, { key: "output_tokens", label: "Output", color: series(2) }]} kind="stack" format={count} bucket={bucket} />
          </div>
          <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <BarList title="Cost by provider" rows={b?.cost_by_provider.map((r) => ({ label: r.provider, value: r.cost_micro, color: providerColor(r.provider) }))} format={money} />
            <BarList title="Cost by model" rows={b?.cost_by_model.map((r) => ({ label: r.model, value: r.cost_micro, color: providerColor(r.provider) }))} format={money} />
            <BarList title="Cost by API key" rows={b?.cost_by_key.map((r) => ({ label: r.name, value: r.cost_micro }))} format={money} />
            <BarList title="Cost by team" hint="Teams you own or administer" rows={teams.data?.map((r) => ({ label: r.name, value: r.cost_micro }))} format={money} />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <TimeChart title="Latency percentiles" hint="Successful requests" data={points.data} series={[...LATENCY]} kind="line" format={duration} bucket={bucket} />
            <TimeChart title="Error rate" hint="Failed requests, excluding those refused by a limit" data={errorPoints} series={[{ key: "error_rate", label: "Error rate", color: "var(--destructive)" }]} kind="area" format={(v) => percent(v)} bucket={bucket} />
          </div>
          <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <BarList title="Requests by provider" rows={b?.requests_by_provider.map((r) => ({ label: r.provider, value: r.requests, color: providerColor(r.provider) }))} format={count} />
            <BarList title="P95 latency by provider" hint="Provider attempts" rows={b?.providers.map((r) => ({ label: r.provider, value: r.p95_ms ?? 0, color: providerColor(r.provider) }))} format={duration} />
            <BarList title="Attempt failure rate" rows={b?.providers.map((r) => ({ label: r.provider, value: rate(r), color: providerColor(r.provider), note: `${r.failed} of ${count(r.attempts)}` }))} format={(v) => percent(v, 2)} />
            <BarList title="Attempt errors" hint="By provider and class" rows={b?.attempt_errors.map((r) => ({ label: `${r.provider}: ${label(r.error_class).toLowerCase()}`, value: r.count, color: "var(--destructive)" }))} format={count} />
          </div>
          <Deployments range={range.query} />
          <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <Card>
              <CardHeader title="APIs" hint="What was called, and whether Relay translated it" />
              <Loaded query={breakdown}>{(d) => <Definition className="px-4 pb-4" items={[
                ...d.requests_by_endpoint.map((e) => [endpointText({ endpoint: e.endpoint, upstream_api: e.upstream_api }), count(e.requests)] as [string, string]),
                ["With images", count(d.requests_by_endpoint.reduce((sum, e) => sum + e.with_images, 0))],
                ["Reasoning, within output tokens", count(d.requests_by_endpoint.reduce((sum, e) => sum + e.reasoning_tokens, 0))],
              ]} />}</Loaded>
            </Card>
            <Card>
              <CardHeader title="Fallbacks" hint="Requests that needed a second provider" />
              <Loaded query={breakdown}>{(d) => <Definition className="px-4 pb-4" items={[["Fallback requests", count(d.fallback.total)], ["Answered in the end", count(d.fallback.succeeded)], ["Success rate", percent(d.fallback.success_rate)]]} />}</Loaded>
            </Card>
            <Card>
              <CardHeader title="Cache" hint="Estimated from the price of the model that answered first" />
              <Loaded query={overview}>{(d) => <Definition className="px-4 pb-4" items={[["Hit rate", percent(d.current.cache_hit_rate)], ["Estimated savings", money(d.current.estimated_saved_micro)], ["Actual spending", money(d.current.cost_micro)]]} />}</Loaded>
            </Card>
            <Card>
              <CardHeader title="Cost certainty" hint="How each charge was established" />
              <Loaded query={breakdown}>{(d) => <Definition className="px-4 pb-4" items={d.cost_by_status.map((s) => [label(s.cost_status), `${money(s.cost_micro)} in ${count(s.charges)}`])} />}</Loaded>
            </Card>
          </div>
        </div>
      )}
    </>
  );
}
