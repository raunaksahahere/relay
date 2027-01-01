"use client";

import type { ColumnDef } from "@tanstack/react-table";
import { KeyRound, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Card, Confirm, CopyButton, EmptyState, Field, Loaded, PageHeader, Select, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, count, date, money } from "@/lib/format";
import type { ApiKey, Policy, Provider } from "@/types/api";

interface NewKey { id: string; key: string }

function RevealKey({ created, onClose }: { created: NewKey | null; onClose: () => void }) {
  return (
    <Dialog open={!!created} onOpenChange={(open) => !open && onClose()}>
      <DialogContent onInteractOutside={(e) => e.preventDefault()}>
        <DialogHeader>
          <DialogTitle>Copy your API key</DialogTitle>
          <DialogDescription>This is the only time it is shown. Relay stores a hash, so a lost key has to be replaced.</DialogDescription>
        </DialogHeader>
        <div className="flex min-w-0 items-center gap-1 rounded-md border bg-card py-2 pr-1.5 pl-3">
          <code className="min-w-0 flex-1 font-mono text-xs break-all" data-testid="new-key">{created?.key}</code>
          <CopyButton text={created?.key ?? ""} label="Copy API key" />
        </div>
        <DialogFooter><Button onClick={onClose}>Done</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function CreateKey({ open, onOpenChange, onCreated }: { open: boolean; onOpenChange: (open: boolean) => void; onCreated: (key: NewKey) => void }) {
  const [name, setName] = useState("");
  const [days, setDays] = useState("90");
  const [scopes, setScopes] = useState<string[]>(["chat", "embeddings", "models"]);
  const [allowed, setAllowed] = useState<string[]>([]);
  const [project, setProject] = useState("");
  const [endUser, setEndUser] = useState("");
  const providers = useTeamQuery<Provider[]>("/providers", { enabled: open });
  const policies = useTeamQuery<Policy[]>("/routing/policies", { enabled: open });
  const options = [...(policies.data?.map((p) => p.alias) ?? []), ...(providers.data?.filter((p) => p.enabled).flatMap((p) => p.models.map((m) => `${p.slug}/${m.upstream_id}`)) ?? [])];
  const toggle = (list: string[], v: string) => (list.includes(v) ? list.filter((x) => x !== v) : [...list, v]);
  const create = useTeamMutation<void, NewKey>({
    path: "/keys", refresh: ["/keys"],
    body: () => ({ name, scopes, allowed_models: allowed, expires_in_days: days ? Number(days) : null, project: project || null, end_user: endUser || null }),
  });
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader><DialogTitle>Create API key</DialogTitle><DialogDescription>Give each application its own key, so you can revoke one without breaking the others.</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={async (e) => {
          e.preventDefault();
          const created = await create.mutateAsync().catch(() => null);
          if (!created) return;
          onOpenChange(false);
          setName("");
          setAllowed([]);
          setProject("");
          setEndUser("");
          onCreated(created);
        }}>
          <Field label="Name">{(p) => <Input {...p} required maxLength={80} placeholder="Production API" value={name} onChange={(e) => setName(e.target.value)} />}</Field>
          <Field label="Expires">{(p) => <Select {...p} className="w-full" value={days} onChange={(e) => setDays(e.target.value)}><option value="7">In 7 days</option><option value="30">In 30 days</option><option value="90">In 90 days</option><option value="365">In a year</option><option value="">Never</option></Select>}</Field>
          <fieldset>
            <legend className="text-sm font-medium">Access</legend>
            {[["chat", "Send chat requests"], ["embeddings", "Create embeddings"], ["models", "List models"], ["read", "Read providers, usage and request metadata (command line, MCP)"], ["import", "Add usage measured by other tools"], ["prompts", "Read prompt templates"], ["keys", "Make short-lived keys that can do no more than this one"], ["tools", "Call the tools granted to the team"], ["simulate", "Start simulations of a routing policy"]].map(([v, text]) => (
              <label key={v} className="mt-2 flex items-center gap-2 text-sm"><input type="checkbox" className="size-4 accent-(--primary)" checked={scopes.includes(v!)} onChange={() => setScopes(toggle(scopes, v!))} />{text}</label>
            ))}
          </fieldset>
          <fieldset>
            <legend className="text-sm font-medium">Allowed models</legend>
            <p className="text-xs text-muted-foreground">None selected means every model of the team.</p>
            <div className="mt-2 max-h-36 space-y-1.5 overflow-y-auto rounded-md border p-2.5">
              {options.map((o) => <label key={o} className="flex items-center gap-2 font-mono text-xs"><input type="checkbox" className="size-3.5 accent-(--primary)" checked={allowed.includes(o)} onChange={() => setAllowed(toggle(allowed, o))} />{o}</label>)}
            </div>
          </fieldset>
          <details className="rounded-md border px-3 py-2">
            <summary className="cursor-pointer text-sm font-medium">Tie to a project or an end user</summary>
            <p className="mt-1 text-xs text-muted-foreground">Everything this key does then counts for them, and a request that names another is refused.</p>
            <div className="mt-3 space-y-3 pb-1">
              <Field label="Project">{(p) => <Input {...p} maxLength={60} pattern="[A-Za-z0-9][A-Za-z0-9._:\-]*" placeholder="website" value={project} onChange={(e) => setProject(e.target.value)} />}</Field>
              <Field label="End user" hint="Kept as a digest, not as you type it.">{(p) => <Input {...p} maxLength={256} value={endUser} onChange={(e) => setEndUser(e.target.value)} />}</Field>
            </div>
          </details>
          <DialogFooter><Button type="submit" disabled={create.isPending || scopes.length === 0 || !name.trim()}>Create key</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function RotateKey({ target, onClose, onCreated }: { target: ApiKey | null; onClose: () => void; onCreated: (key: NewKey) => void }) {
  const [grace, setGrace] = useState("60");
  const rotate = useTeamMutation<void, NewKey>({ path: () => `/keys/${target!.id}/rotate`, body: () => ({ grace_minutes: Number(grace) }), refresh: ["/keys"] });
  return (
    <Dialog open={!!target} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader><DialogTitle>Rotate {target?.name}</DialogTitle><DialogDescription>Creates a replacement with the same settings. The old key keeps working for the time you choose.</DialogDescription></DialogHeader>
        <Field label="Old key stops working">{(p) => <Select {...p} className="w-full" value={grace} onChange={(e) => setGrace(e.target.value)}><option value="0">Immediately</option><option value="60">After 1 hour</option><option value="1440">After 24 hours</option><option value="10080">After 7 days</option></Select>}</Field>
        <DialogFooter><Button disabled={rotate.isPending} onClick={async () => { const created = await rotate.mutateAsync().catch(() => null); if (created) { onClose(); onCreated(created); } }}>Rotate key</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function KeysPage() {
  const { can } = useTeam();
  const params = useSearchParams();
  const router = useRouter();
  const manage = can("manage_keys");
  const keys = useTeamQuery<ApiKey[]>("/keys");
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<NewKey | null>(null);
  const [rotating, setRotating] = useState<ApiKey | null>(null);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const open = manage && (creating || params.get("create") === "1");
  const setOpen = (value: boolean) => { setCreating(value); if (!value && params.get("create")) router.replace("/app/keys"); };
  const revoke = useTeamMutation<string>({ method: "DELETE", path: (id) => `/keys/${id}`, success: "Key revoked", refresh: ["/keys"] });
  const columns: ColumnDef<ApiKey, unknown>[] = [
    { accessorKey: "name", header: "Name", cell: ({ row }) => <span className="font-medium">{row.original.name}{row.original.parent_id && <span className="block text-xs font-normal text-muted-foreground">Made by another key</span>}</span> },
    { accessorKey: "masked", header: "Key", enableSorting: false, cell: ({ row }) => <code className="text-xs text-muted-foreground">{row.original.masked}</code> },
    { accessorKey: "status", header: "Status", cell: ({ row }) => <StatusBadge status={row.original.status} /> },
    { id: "access", header: "Access", enableSorting: false, cell: ({ row: { original: k } }) => <span title={k.allowed_models.join(", ")}>{k.scopes.join(", ")}{k.allowed_models.length > 0 && `; ${k.allowed_models.length} model${k.allowed_models.length > 1 ? "s" : ""}`}{k.project && <span className="block text-xs text-muted-foreground">Project: {k.project}</span>}{k.end_user && <span className="block text-xs text-muted-foreground">One end user</span>}</span> },
    { accessorKey: "last_used_at", header: "Last used", cell: ({ row }) => <span className="text-muted-foreground">{ago(row.original.last_used_at)}</span> },
    { accessorKey: "expires_at", header: "Expires", cell: ({ row }) => <span className="text-muted-foreground">{row.original.expires_at ? date(row.original.expires_at) : "Never"}</span> },
    { accessorKey: "requests_30d", header: "Requests (30d)", meta: { align: "right" }, cell: ({ row }) => count(row.original.requests_30d) },
    { accessorKey: "tokens_30d", header: "Tokens (30d)", meta: { align: "right" }, cell: ({ row }) => count(row.original.tokens_30d) },
    { accessorKey: "cost_micro_30d", header: "Cost (30d)", meta: { align: "right" }, cell: ({ row }) => money(row.original.cost_micro_30d) },
    ...(manage ? [{
      id: "actions", header: () => <span className="sr-only">Actions</span>, enableSorting: false, meta: { align: "right" as const },
      cell: ({ row: { original: k } }: { row: { original: ApiKey } }) => k.status === "active" && (
        <span className="inline-flex gap-1">
          {!k.parent_id && <Button variant="ghost" size="icon-sm" aria-label={`Rotate ${k.name}`} title="Rotate" onClick={() => setRotating(k)}><RefreshCw /></Button>}
          <Button variant="ghost" size="icon-sm" aria-label={`Revoke ${k.name}`} title="Revoke" onClick={() => setRevoking(k)}><Trash2 /></Button>
        </span>
      ),
    }] : []),
  ];
  const createButton = manage && <Button size="sm" onClick={() => setOpen(true)}><Plus /> Create key</Button>;
  return (
    <>
      <PageHeader title="API keys" description="Applications use these to call the gateway." actions={createButton} />
      <Card><Loaded query={keys}>{(rows) => <DataTable columns={columns} rows={rows} rowId={(k) => k.id} empty={<EmptyState icon={KeyRound} title="No API keys yet" action={createButton}>Create one to call Relay from your application.</EmptyState>} />}</Loaded></Card>
      <CreateKey open={open} onOpenChange={setOpen} onCreated={setCreated} />
      <RotateKey key={rotating?.id} target={rotating} onClose={() => setRotating(null)} onCreated={setCreated} />
      <RevealKey created={created} onClose={() => setCreated(null)} />
      <Confirm open={!!revoking} onOpenChange={(o) => !o && setRevoking(null)} title={`Revoke ${revoking?.name}?`} action="Revoke key" pending={revoke.isPending}
        onConfirm={() => revoke.mutate(revoking!.id, { onSettled: () => setRevoking(null) })}>
        Requests with this key fail from the next call on. This cannot be undone.
      </Confirm>
    </>
  );
}
