"use client";

import { ShieldAlert, Terminal } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Card, EmptyState, ErrorState, Field, PageHeader, Rows, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ApiError } from "@/lib/api";

const CODE = /^[A-Z]{4}-[A-Z]{4}$/;
const ACCESS = [
  ["chat", "Send chat requests"], ["embeddings", "Create embeddings"], ["models", "List models"],
  ["read", "Read providers, usage and request metadata"],
  ["keys", "Make short-lived keys, such as one for each relay launch"],
] as const;

export const formatCode = (text: string) => {
  const letters = text.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 8);
  return letters.length > 4 ? `${letters.slice(0, 4)}-${letters.slice(4)}` : letters;
};

function EnterCode() {
  const router = useRouter();
  const [code, setCode] = useState("");
  return (
    <form className="max-w-sm space-y-4" onSubmit={(e) => { e.preventDefault(); router.replace(`/app/cli?code=${code}`); }}>
      <Field label="Code" hint="Shown by relay login in your terminal.">{(p) => <Input {...p} required pattern="[A-Z]{4}-[A-Z]{4}" autoComplete="off" autoFocus className="font-mono tracking-widest" value={code} onChange={(e) => setCode(formatCode(e.target.value))} />}</Field>
      <Button type="submit" disabled={!CODE.test(code)}>Continue</Button>
    </form>
  );
}

function Approve({ code }: { code: string }) {
  const { team } = useTeam();
  const found = useTeamQuery<{ client: string; ip: string; same_address: boolean }>(`/cli-logins/${code}`, { staleTime: Infinity });
  const [scopes, setScopes] = useState<string[]>(ACCESS.map(([id]) => id));
  const [days, setDays] = useState("7");
  const [limit, setLimit] = useState("");
  const [outcome, setOutcome] = useState<"approved" | "declined" | null>(null);
  const approve = useTeamMutation({
    path: `/cli-logins/${code}/approve`, refresh: ["/keys", "/budgets"],
    body: () => ({ scopes, expires_in_days: Number(days), limit_usd: limit || null }),
  });
  const deny = useTeamMutation({ path: `/cli-logins/${code}/deny`, refresh: [] });
  if (outcome) return <EmptyState icon={Terminal} title={outcome === "approved" ? "Approved" : "Declined"}>{outcome === "approved" ? "Return to your terminal, which finishes the sign-in. The key is listed under API keys, where you can revoke it." : "The terminal gets no access."}</EmptyState>;
  if (found.error) {
    const unknown = found.error instanceof ApiError && found.error.status === 404;
    return unknown ? <EmptyState icon={Terminal} title="This code is not valid">It may have expired or been used already. Run relay login again.</EmptyState> : <ErrorState error={found.error} retry={() => found.refetch()} />;
  }
  if (!found.data) return <Rows n={3} />;
  return (
    <form className="max-w-md space-y-5" onSubmit={(e) => { e.preventDefault(); approve.mutate(undefined, { onSuccess: () => setOutcome("approved") }); }}>
      <p className="text-sm"><strong className="font-medium">{found.data.client}</strong> asks for an API key of <strong className="font-medium">{team.name}</strong>. Your terminal must show this code:</p>
      <p className="font-mono text-2xl tracking-widest" data-testid="login-code">{code}</p>
      <p className="flex gap-2 rounded-md border border-warning/25 bg-warning/10 p-3 text-sm"><ShieldAlert className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden /><span>Approve only if you started this yourself just now. {!found.data.same_address && `It was started from another address (${found.data.ip}) than yours.`}</span></p>
      <fieldset>
        <legend className="text-sm font-medium">Access</legend>
        {ACCESS.map(([id, text]) => <label key={id} className="mt-2 flex items-center gap-2 text-sm"><input type="checkbox" className="size-4 accent-(--primary)" checked={scopes.includes(id)} onChange={() => setScopes(scopes.includes(id) ? scopes.filter((s) => s !== id) : [...scopes, id])} />{text}</label>)}
      </fieldset>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Expires">{(p) => <Select {...p} className="w-full" value={days} onChange={(e) => setDays(e.target.value)}><option value="1">In 1 day</option><option value="7">In 7 days</option><option value="30">In 30 days</option><option value="90">In 90 days</option></Select>}</Field>
        <Field label="Daily limit in USD" hint="Empty: only the team's budgets.">{(p) => <Input {...p} type="number" min="0.01" step="0.01" inputMode="decimal" value={limit} onChange={(e) => setLimit(e.target.value)} />}</Field>
      </div>
      <div className="flex gap-2">
        <Button type="submit" disabled={!scopes.length || approve.isPending || deny.isPending}>Approve</Button>
        <Button type="button" variant="outline" disabled={approve.isPending || deny.isPending} onClick={() => deny.mutate(undefined, { onSuccess: () => setOutcome("declined") })}>Decline</Button>
      </div>
    </form>
  );
}

export function CliPage() {
  const { can } = useTeam();
  const code = formatCode(useSearchParams().get("code") ?? "");
  return (
    <>
      <PageHeader title="Approve a sign-in" description="Gives the relay command on a computer a limited key that expires." />
      <Card className="p-5">
        {!can("manage_keys") ? <EmptyState icon={Terminal} title="Your role cannot create keys">Ask a developer, admin or owner of this team, or switch to another team.</EmptyState> : CODE.test(code) ? <Approve key={code} code={code} /> : <EnterCode />}
      </Card>
    </>
  );
}
