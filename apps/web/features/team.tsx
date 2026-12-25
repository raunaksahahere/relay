"use client";

import { Trash2, UserPlus } from "lucide-react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Badge, Card, CardHeader, Confirm, CopyButton, ErrorState, Field, Loaded, PageHeader, Rows, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { api } from "@/lib/api";
import { ago, date, dateTime, label } from "@/lib/format";
import type { AuditEntry, Invitation, Member, Role } from "@/types/api";

const ROLES: Record<Role, string> = {
  OWNER: "Everything, including retention, content logging and ownership",
  ADMIN: "Providers, routing, budgets, limits and members",
  DEVELOPER: "Keys, playground, Failover Lab and alerts",
  VIEWER: "Read dashboards and logs",
};

function InviteDialog({ onClose }: { onClose: () => void }) {
  const { team } = useTeam();
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<Role>("DEVELOPER");
  const invite = useTeamMutation<void, { url: string }>({ path: "/invitations", body: () => ({ email, role }), refresh: ["/invitations", "/audit"] });
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader><DialogTitle>Invite to {team.name}</DialogTitle><DialogDescription>{invite.data ? "Send this link to the person yourself; Relay does not send email. It is shown once and works for one person." : "The invitation only works for this email address."}</DialogDescription></DialogHeader>
        {invite.data ? (
          <><div className="flex min-w-0 items-center gap-1 rounded-md border bg-card py-2 pr-1.5 pl-3"><code className="min-w-0 flex-1 text-xs break-all" data-testid="invite-url">{invite.data.url}</code><CopyButton text={invite.data.url} label="Copy invitation link" /></div><DialogFooter><Button onClick={onClose}>Done</Button></DialogFooter></>
        ) : (
          <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); invite.mutate(); }}>
            <Field label="Email">{(p) => <Input {...p} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} />}</Field>
            <Field label="Role" hint={ROLES[role]}>{(p) => <Select {...p} className="w-full" value={role} onChange={(e) => setRole(e.target.value as Role)}>{(Object.keys(ROLES) as Role[]).filter((r) => r !== "OWNER" || team.role === "OWNER").map((r) => <option key={r} value={r}>{label(r)}</option>)}</Select>}</Field>
            <DialogFooter><Button type="submit" disabled={invite.isPending}>Create invitation</Button></DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}

function AuditLog() {
  const { team } = useTeam();
  const log = useInfiniteQuery({
    queryKey: ["team", team.id, "/audit"],
    queryFn: ({ pageParam, signal }) => api<{ items: AuditEntry[]; next_cursor: string | null }>(`/teams/${team.id}/audit${pageParam && `?cursor=${encodeURIComponent(pageParam)}`}`, { signal }),
    initialPageParam: "", getNextPageParam: (p) => p.next_cursor,
  });
  if (log.error && !log.data) return <ErrorState error={log.error} retry={() => log.refetch()} />;
  if (!log.data) return <Rows />;
  const items = log.data.pages.flatMap((p) => p.items);
  if (items.length === 0) return <p className="px-4 py-5 text-sm text-muted-foreground">No changes recorded yet.</p>;
  return (
    <>
      <ul className="divide-y text-sm">
        {items.map((a) => (
          <li key={a.id} className="flex flex-wrap items-baseline gap-x-4 gap-y-1 px-4 py-2.5">
            <span className="w-36 text-muted-foreground tabular-nums">{dateTime(a.created_at)}</span>
            <span className="font-mono text-xs">{a.action}</span>
            <span className="min-w-0 flex-1 truncate text-muted-foreground" title={JSON.stringify(a.details)}>{Object.entries(a.details).map(([k, v]) => `${label(k)}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join(", ")}</span>
            <span>{a.actor}</span>
          </li>
        ))}
      </ul>
      {log.hasNextPage && <div className="border-t p-3 text-center"><Button variant="ghost" size="sm" disabled={log.isFetchingNextPage} onClick={() => log.fetchNextPage()}>Load more</Button></div>}
    </>
  );
}

export function MembersPage() {
  const { can, me, team } = useTeam();
  const manage = can("manage_members");
  const members = useTeamQuery<Member[]>("/members");
  const invitations = useTeamQuery<Invitation[]>("/invitations", { enabled: manage });
  const [inviting, setInviting] = useState(false);
  const [removing, setRemoving] = useState<Member | null>(null);
  const setRole = useTeamMutation<{ id: string; role: Role }>({ method: "PATCH", path: (v) => `/members/${v.id}`, body: ({ role }) => ({ role }), success: "Role changed", refresh: ["/members", "/audit", ""] });
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/members/${id}`, success: "Member removed", refresh: ["/members", "/audit"] });
  const cancel = useTeamMutation<string>({ method: "DELETE", path: (id) => `/invitations/${id}`, success: "Invitation cancelled", refresh: ["/invitations", "/audit"] });
  return (
    <>
      <PageHeader title="Members" actions={manage && <Button size="sm" onClick={() => setInviting(true)}><UserPlus /> Invite</Button>} />
      <Tabs defaultValue="members">
        <TabsList><TabsTrigger value="members">Members</TabsTrigger>{can("view_audit") && <TabsTrigger value="audit">Audit log</TabsTrigger>}</TabsList>
        <TabsContent value="members" className="space-y-4 pt-2">
          <Card><Loaded query={members}>{(rows) => (
            <ul className="divide-y">{rows.map((m) => (
              <li key={m.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 text-sm">
                <div className="min-w-0 flex-1 basis-56"><p className="font-medium">{m.name}{m.id === me.user.id && <span className="font-normal text-muted-foreground"> (you)</span>}</p><p className="truncate text-muted-foreground">{m.email}</p></div>
                <span className="text-xs text-muted-foreground">Joined {date(m.created_at)}</span>
                {manage && (m.role !== "OWNER" || team.role === "OWNER") ? (
                  <Select aria-label={`Role of ${m.name}`} value={m.role} disabled={setRole.isPending} onChange={(e) => setRole.mutate({ id: m.id, role: e.target.value as Role })}>{(Object.keys(ROLES) as Role[]).map((r) => <option key={r} value={r} disabled={r === "OWNER" && team.role !== "OWNER"}>{label(r)}</option>)}</Select>
                ) : <Badge>{label(m.role)}</Badge>}
                {manage && <Button variant="ghost" size="icon-sm" aria-label={`Remove ${m.name}`} onClick={() => setRemoving(m)}><Trash2 /></Button>}
              </li>))}</ul>
          )}</Loaded></Card>
          {manage && !!invitations.data?.length && (
            <Card><CardHeader title="Open invitations" /><ul className="divide-y">{invitations.data.map((i) => (
              <li key={i.id} className="flex flex-wrap items-center gap-4 px-4 py-2.5 text-sm"><span className="min-w-0 flex-1 truncate">{i.email}</span><Badge>{label(i.role)}</Badge><span className="text-xs text-muted-foreground">{i.expired ? "Expired" : `Expires ${ago(i.expires_at)}`}</span><Button variant="ghost" size="sm" onClick={() => cancel.mutate(i.id)}>Cancel</Button></li>))}</ul></Card>
          )}
          <Card><CardHeader title="What each role can do" /><dl className="space-y-2 px-4 pb-4 text-sm">{Object.entries(ROLES).map(([r, text]) => <div key={r} className="flex gap-4"><dt className="w-24 shrink-0">{label(r)}</dt><dd className="text-muted-foreground">{text}</dd></div>)}</dl></Card>
        </TabsContent>
        <TabsContent value="audit" className="pt-2"><Card><AuditLog /></Card></TabsContent>
      </Tabs>
      {inviting && <InviteDialog onClose={() => setInviting(false)} />}
      <Confirm open={!!removing} onOpenChange={(o) => !o && setRemoving(null)} title={`Remove ${removing?.name}?`} action="Remove member" pending={remove.isPending} onConfirm={() => remove.mutate(removing!.id, { onSettled: () => setRemoving(null) })}>They lose access to {team.name} at once. API keys they created keep working.</Confirm>
    </>
  );
}
