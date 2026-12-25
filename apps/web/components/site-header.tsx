"use client";

import Link from "next/link";

import { Logo } from "@/components/logo";
import { Button } from "@/components/ui/button";
import { useConfig, useMe } from "@/hooks/use-session";

export function SiteHeader() {
  const me = useMe();
  const config = useConfig();
  return (
    <header className="border-b">
      <div className="mx-auto flex h-14 max-w-6xl items-center gap-6 px-5">
        <Link href="/" className="flex rounded outline-none focus-visible:ring-2 focus-visible:ring-ring"><Logo /></Link>
        <nav aria-label="Site" className="flex items-center gap-5 text-sm text-muted-foreground">
          <Link href="/#features" className="hidden hover:text-foreground sm:block">Features</Link>
          <Link href="/#architecture" className="hidden hover:text-foreground sm:block">Architecture</Link>
          <Link href="/docs" className="hover:text-foreground">Docs</Link>
          {config.data?.github_url && <a href={config.data.github_url} className="hover:text-foreground max-[399px]:hidden">GitHub</a>}
        </nav>
        <div className="ml-auto flex items-center gap-2">
          {me.data ? <Button asChild size="sm"><Link href="/app">Open dashboard</Link></Button> : <Button asChild size="sm" variant="ghost"><Link href="/signin">Sign in</Link></Button>}
        </div>
      </div>
    </header>
  );
}
