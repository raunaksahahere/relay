"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Field, Rows } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useMe } from "@/hooks/use-session";
import { ApiError, api, errorMessage } from "@/lib/api";

/** For somebody without a team. The rest of the setup is a page of the dashboard. */
export default function OnboardingPage() {
  const me = useMe();
  const router = useRouter();
  const client = useQueryClient();
  const [name, setName] = useState("");
  const signedOut = me.error instanceof ApiError && me.error.status === 401;
  const hasTeam = !!me.data?.teams.length;
  useEffect(() => {
    if (signedOut) router.replace("/signin?next=/onboarding");
    else if (hasTeam) router.replace("/app/start");
  }, [signedOut, hasTeam, router]);
  const create = useMutation({
    mutationFn: () => api("/teams", { method: "POST", body: { name } }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["me"] }),
    onError: (error) => toast.error(errorMessage(error)),
  });
  if (!me.data || hasTeam) return <Rows />;
  return (
    <>
      <h1 className="mb-6 text-xl font-semibold tracking-tight">Create a team</h1>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
        <Field label="Team name" hint="Keys, budgets and logs belong to a team.">{(p) => <Input {...p} required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
        <Button type="submit" disabled={create.isPending}>Create team</Button>
      </form>
    </>
  );
}
