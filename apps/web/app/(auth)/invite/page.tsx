"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useSyncExternalStore } from "react";
import { toast } from "sonner";

import { ErrorState, Rows } from "@/components/common";
import { Button } from "@/components/ui/button";
import { SignUpForm } from "@/features/auth";
import { useMe } from "@/hooks/use-session";
import { api, errorMessage } from "@/lib/api";
import { label } from "@/lib/format";

interface Preview { team_name: string; email: string; role: string; has_account: boolean }

/** The token sits in the URL fragment, so it never reaches server logs or referrers. */
export default function InvitePage() {
  const token = useSyncExternalStore(() => () => {}, () => window.location.hash.slice(1), () => null);
  const router = useRouter();
  const client = useQueryClient();
  const me = useMe();
  const preview = useQuery({
    queryKey: ["invitation", token],
    queryFn: () => api<Preview>("/invitations/preview", { method: "POST", body: { token } }),
    enabled: !!token,
    retry: false,
  });
  const accept = useMutation({
    mutationFn: () => api<{ team_id: string }>("/invitations/accept", { method: "POST", body: { token } }),
    onSuccess: ({ team_id }) => {
      localStorage.setItem("relay:team", team_id);
      client.clear();
      router.replace("/app");
    },
    onError: (error) => toast.error(errorMessage(error)),
  });
  if (token === "") return <ErrorState error={new Error("This invitation link is incomplete. Ask for a new one.")} />;
  if (preview.error) return <ErrorState error={preview.error} />;
  if (!preview.data || !token || me.isPending) return <Rows />;
  const { team_name, email, role, has_account } = preview.data;
  if (me.data) {
    const matches = me.data.user.email.toLowerCase() === email.toLowerCase();
    return (
      <>
        <h1 className="text-xl font-semibold tracking-tight">Join {team_name}</h1>
        <p className="mt-2 text-sm text-muted-foreground">
          {matches ? `You will join as ${label(role).toLowerCase()}.` : `This invitation is for ${email}, and you are signed in as ${me.data.user.email}. Sign in with the invited address to accept it.`}
        </p>
        <Button className="mt-6" disabled={!matches || accept.isPending} onClick={() => accept.mutate()}>Accept invitation</Button>
      </>
    );
  }
  if (has_account) {
    return (
      <>
        <h1 className="text-xl font-semibold tracking-tight">Join {team_name}</h1>
        <p className="mt-2 text-sm text-muted-foreground">You already have an account for {email}. Sign in to accept.</p>
        <Button asChild className="mt-6"><Link href={`/signin?next=${encodeURIComponent(`/invite#${token}`)}`}>Sign in</Link></Button>
      </>
    );
  }
  return <SignUpForm invitation={{ token, email, team: team_name }} />;
}
