"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { toast } from "sonner";

import { Field } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useTeam } from "@/hooks/use-session";
import { api, errorMessage } from "@/lib/api";

export function CreateTeamDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [name, setName] = useState("");
  const client = useQueryClient();
  const { switchTeam } = useTeam();
  const create = useMutation({
    mutationFn: () => api<{ id: string }>("/teams", { method: "POST", body: { name } }),
    onSuccess: async ({ id }) => {
      await client.invalidateQueries({ queryKey: ["me"] });
      switchTeam(id);
      toast.success(`${name} created`);
      setName("");
      onOpenChange(false);
    },
    onError: (error) => toast.error(errorMessage(error)),
  });
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader>
          <DialogTitle>Create team</DialogTitle>
          <DialogDescription>Teams have their own keys, providers, budgets and logs.</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
          <Field label="Team name">{(p) => <Input {...p} required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
          <DialogFooter><Button type="submit" disabled={create.isPending || !name.trim()}>Create team</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
