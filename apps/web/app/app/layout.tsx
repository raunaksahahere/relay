"use client";

import { useRouter } from "next/navigation";
import { Suspense, useEffect } from "react";

import { ErrorState, Rows } from "@/components/common";
import { Mark } from "@/components/logo";
import { Shell } from "@/components/shell";
import { TeamProvider, useMe } from "@/hooks/use-session";
import { ApiError } from "@/lib/api";

function Splash({ error, retry }: { error?: unknown; retry?: () => void }) {
  return (
    <div className="flex min-h-screen items-center justify-center" role="status" aria-label="Loading Relay">
      {error ? <ErrorState error={error} retry={retry} /> : <Mark className="size-7 animate-pulse" />}
    </div>
  );
}

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const me = useMe();
  const router = useRouter();
  const signedOut = me.error instanceof ApiError && me.error.status === 401;
  const noTeam = me.data?.teams.length === 0;
  useEffect(() => {
    if (signedOut) router.replace(`/signin?next=${encodeURIComponent(window.location.pathname + window.location.search)}`);
    else if (noTeam) router.replace("/onboarding");
  }, [signedOut, noTeam, router]);

  if (!me.data || noTeam) return <Splash error={signedOut ? undefined : me.error} retry={() => me.refetch()} />;
  return (
    <TeamProvider me={me.data} fallback={(error) => <Splash error={error} retry={() => me.refetch()} />}>
      <Shell><Suspense fallback={<Rows />}>{children}</Suspense></Shell>
    </TeamProvider>
  );
}
