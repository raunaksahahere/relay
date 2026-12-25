"use client";

import { useEffect } from "react";

import { Button } from "@/components/ui/button";

export default function ErrorPage({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  useEffect(() => console.error(error), [error]);
  return (
    <main className="flex min-h-[60vh] flex-col items-center justify-center gap-3 px-6 text-center">
      <h1 className="text-lg font-semibold">This page stopped working</h1>
      <p className="max-w-sm text-sm text-muted-foreground">An unexpected error occurred while drawing it. Your data is not affected.</p>
      <Button onClick={reset}>Reload this page</Button>
    </main>
  );
}
