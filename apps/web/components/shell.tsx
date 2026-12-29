"use client";

import { ChevronsUpDown, LogOut, Menu, Monitor, Moon, PanelLeft, Plus, Search, Sun } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useTheme } from "next-themes";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { toast } from "sonner";
import { useQueryClient } from "@tanstack/react-query";

import { Badge } from "@/components/common";
import { CreateTeamDialog } from "@/components/create-team";
import { Logo, Mark } from "@/components/logo";
import { Button } from "@/components/ui/button";
import { CommandDialog, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuRadioGroup,
  DropdownMenuRadioItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";
import { useConfig, useTeam, useTeamQuery } from "@/hooks/use-session";
import { api, errorMessage } from "@/lib/api";
import { label } from "@/lib/format";
import { DOCS, NAV } from "@/lib/nav";
import { cn } from "@/lib/utils";
import type { Alert } from "@/types/api";

export function useSignOut() {
  const client = useQueryClient();
  const router = useRouter();
  return async () => {
    try {
      await api("/auth/logout", { method: "POST" });
    } catch (error) {
      toast.error(errorMessage(error));
      return;
    }
    client.clear();
    router.replace("/signin");
  };
}

function TeamSwitcher() {
  const { me, team, switchTeam } = useTeam();
  const [creating, setCreating] = useState(false);
  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button type="button" aria-label={`Team: ${team.name}. Switch team`}
            className="flex w-full items-center gap-2.5 rounded-md border bg-card px-2.5 py-2 text-left text-sm outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring">
            <span className="flex size-6 shrink-0 items-center justify-center rounded bg-accent text-xs font-semibold" aria-hidden>{team.name.charAt(0).toUpperCase()}</span>
            <span className="min-w-0 flex-1">
              <span className="block truncate leading-tight font-medium">{team.name}</span>
              <span className="block text-[11px] leading-tight text-muted-foreground">{label(team.role)}</span>
            </span>
            <ChevronsUpDown className="size-3.5 text-muted-foreground" aria-hidden />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" className="w-56">
          <DropdownMenuLabel className="text-xs text-muted-foreground">Teams</DropdownMenuLabel>
          <DropdownMenuRadioGroup value={team.id} onValueChange={switchTeam}>
            {me.teams.map((t) => <DropdownMenuRadioItem key={t.id} value={t.id}>{t.name}</DropdownMenuRadioItem>)}
          </DropdownMenuRadioGroup>
          <DropdownMenuSeparator />
          <DropdownMenuItem onSelect={() => setCreating(true)}><Plus /> Create team</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      <CreateTeamDialog open={creating} onOpenChange={setCreating} />
    </>
  );
}

function Nav({ onNavigate }: { onNavigate?: () => void }) {
  const pathname = usePathname();
  const { can } = useTeam();
  const alerts = useTeamQuery<Alert[]>("/alerts?status=live", { refetchInterval: 15_000 });
  const open = alerts.data?.filter((a) => a.status === "open").length ?? 0;
  return (
    <nav aria-label="Main" className="flex-1 space-y-5 overflow-y-auto px-3 py-4">
      {NAV.map((group) => (
        <div key={group.title}>
          <p className="mb-1 px-2 text-[11px] font-medium text-muted-foreground">{group.title}</p>
          {group.items.filter((i) => !i.needs || can(i.needs)).map((item) => {
            const active = item.href === "/app" ? pathname === "/app" : pathname.startsWith(item.href);
            return (
              <Link key={item.href} href={item.href} onClick={onNavigate} aria-current={active ? "page" : undefined}
                className={cn("flex h-8 items-center gap-2.5 rounded-md px-2 text-sm text-muted-foreground outline-none hover:bg-accent hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", active && "bg-accent font-medium text-foreground")}>
                <item.icon className={cn("size-4", active && "text-primary")} aria-hidden />
                {item.label}
                {item.href === "/app/alerts" && open > 0 && (
                  <span className="ml-auto rounded bg-destructive/15 px-1.5 text-[11px] font-medium text-destructive" aria-label={`${open} open`}>{open}</span>
                )}
              </Link>
            );
          })}
        </div>
      ))}
    </nav>
  );
}

function SidebarBody({ onNavigate }: { onNavigate?: () => void }) {
  return (
    <div className="flex h-full flex-col">
      <div className="flex h-14 shrink-0 items-center px-5"><Link href="/" className="rounded outline-none focus-visible:ring-2 focus-visible:ring-ring"><Logo /></Link></div>
      <div className="px-3"><TeamSwitcher /></div>
      <Nav onNavigate={onNavigate} />
      <div className="border-t px-3 py-3">
        <Link href={DOCS.href} onClick={onNavigate} className="flex h-8 items-center gap-2.5 rounded-md px-2 text-sm text-muted-foreground hover:bg-accent hover:text-foreground">
          <DOCS.icon className="size-4" aria-hidden /> {DOCS.label}
        </Link>
      </div>
    </div>
  );
}

function Palette({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const router = useRouter();
  const { me, team, switchTeam, can } = useTeam();
  const { setTheme } = useTheme();
  const signOut = useSignOut();
  const run = (action: () => void) => () => { onOpenChange(false); action(); };
  // Reopened during its closing animation, the dialog would still hold the last search.
  const [query, setQuery] = useState("");
  const [wasOpen, setWasOpen] = useState(open);
  if (open !== wasOpen) { setWasOpen(open); setQuery(""); }
  return (
    <CommandDialog open={open} onOpenChange={onOpenChange} title="Command palette" description="Search pages and actions">
      <CommandInput value={query} onValueChange={setQuery} placeholder="Search pages and actions…" />
      <CommandList>
        <CommandEmpty>Nothing matches.</CommandEmpty>
        <CommandGroup heading="Go to">
          {[...NAV.flatMap((g) => g.items), DOCS].map((item) => (
            <CommandItem key={item.href} value={`${item.label} ${item.keywords ?? ""}`} onSelect={run(() => router.push(item.href))}>
              <item.icon /> {item.label}
            </CommandItem>
          ))}
        </CommandGroup>
        <CommandGroup heading="Actions">
          {can("manage_keys") && <CommandItem onSelect={run(() => router.push("/app/keys?create=1"))}><Plus /> Create API key</CommandItem>}
          <CommandItem onSelect={run(() => setTheme("light"))}><Sun /> Use light theme</CommandItem>
          <CommandItem onSelect={run(() => setTheme("dark"))}><Moon /> Use dark theme</CommandItem>
          <CommandItem onSelect={run(signOut)}><LogOut /> Sign out</CommandItem>
        </CommandGroup>
        {me.teams.length > 1 && (
          <CommandGroup heading="Switch team">
            {me.teams.filter((t) => t.id !== team.id).map((t) => (
              <CommandItem key={t.id} value={`team ${t.name}`} onSelect={run(() => switchTeam(t.id))}>{t.name}</CommandItem>
            ))}
          </CommandGroup>
        )}
      </CommandList>
    </CommandDialog>
  );
}

function UserMenu() {
  const { me } = useTeam();
  const { theme, setTheme } = useTheme();
  const signOut = useSignOut();
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button type="button" aria-label="Account menu" className="flex size-8 items-center justify-center rounded-full border bg-accent text-xs font-semibold outline-none hover:border-input focus-visible:ring-2 focus-visible:ring-ring">
          {me.user.name.charAt(0).toUpperCase()}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-56">
        <DropdownMenuLabel>
          <p className="truncate text-sm">{me.user.name}</p>
          <p className="truncate text-xs font-normal text-muted-foreground">{me.user.email}</p>
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuRadioGroup value={theme} onValueChange={setTheme}>
          <DropdownMenuRadioItem value="dark"><Moon /> Dark</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="light"><Sun /> Light</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="system"><Monitor /> System</DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={signOut}><LogOut /> Sign out</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

const RANK = { info: 0, warning: 1, critical: 2, none: 3 };

/** Announces alerts that open while the dashboard is in view. */
function useAlertToasts() {
  const { me, team } = useTeam();
  const router = useRouter();
  const minimum = RANK[me.user.preferences.notify_severity ?? "warning"];
  const alerts = useTeamQuery<Alert[]>("/alerts?status=live", { refetchInterval: 15_000 });
  const known = useRef<{ team: string; ids: Set<string> } | null>(null);
  useEffect(() => {
    if (!alerts.data) return;
    const ids = new Set(alerts.data.map((a) => a.id));
    const before = known.current?.team === team.id ? known.current.ids : null;
    known.current = { team: team.id, ids };
    if (!before) return; // alerts that were already open are not news
    for (const a of alerts.data) {
      if (before.has(a.id) || a.status !== "open" || RANK[a.severity] < minimum) continue;
      toast.warning(a.title, { description: a.description, action: { label: "View", onClick: () => router.push("/app/alerts") } });
    }
  }, [alerts.data, team.id, minimum, router]);
}

const COLLAPSED = "relay.sidebar-collapsed";

function useSidebar() {
  const collapsed = useSyncExternalStore(
    (changed) => { window.addEventListener("storage", changed); return () => window.removeEventListener("storage", changed); },
    () => localStorage.getItem(COLLAPSED) === "1",
    () => false,
  );
  const toggle = () => {
    localStorage.setItem(COLLAPSED, collapsed ? "0" : "1");
    window.dispatchEvent(new StorageEvent("storage", { key: COLLAPSED }));
  };
  return [collapsed, toggle] as const;
}

export function Shell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const { team } = useTeam();
  const config = useConfig();
  useAlertToasts();
  const [menu, setMenu] = useState(false);
  const [palette, setPalette] = useState(false);
  const [collapsed, toggleSidebar] = useSidebar();
  const page = NAV.flatMap((g) => g.items.map((i) => ({ ...i, group: g.title })))
    .filter((i) => (i.href === "/app" ? pathname === "/app" : pathname.startsWith(i.href)))[0];

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key.toLowerCase() === "k" && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        setPalette((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <div className={cn("min-h-screen", !collapsed && "lg:pl-60")}>
      <a href="#main" className="sr-only z-50 rounded bg-primary px-3 py-2 text-sm text-primary-foreground focus:not-sr-only focus:fixed focus:top-2 focus:left-2">Skip to content</a>
      {!collapsed && <aside id="sidebar" className="fixed inset-y-0 left-0 hidden w-60 border-r bg-background lg:block"><SidebarBody /></aside>}
      <Sheet open={menu} onOpenChange={setMenu}>
        <SheetContent side="left" className="w-64 p-0">
          <SheetTitle className="sr-only">Navigation</SheetTitle>
          <SheetDescription className="sr-only">Pages and team switcher</SheetDescription>
          <SidebarBody onNavigate={() => setMenu(false)} />
        </SheetContent>
      </Sheet>
      <header className="sticky top-0 z-30 flex h-14 items-center gap-3 border-b bg-background px-4 lg:px-6">
        <Button variant="ghost" size="icon-sm" className="lg:hidden" aria-label="Open navigation" onClick={() => setMenu(true)}><Menu /></Button>
        <Button variant="ghost" size="icon-sm" className="hidden lg:inline-flex" aria-label={collapsed ? "Show sidebar" : "Hide sidebar"} aria-expanded={!collapsed} onClick={toggleSidebar}><PanelLeft /></Button>
        <Mark className="lg:hidden" />
        <nav aria-label="Breadcrumb" className="hidden min-w-0 text-sm sm:block">
          <ol className="flex items-center gap-2 text-muted-foreground">
            <li className="truncate">{team.name}</li>
            <li aria-hidden>/</li>
            <li className="truncate text-foreground" aria-current="page">{page?.label ?? (pathname === "/app/cli" ? "Approve a sign-in" : "")}</li>
          </ol>
        </nav>
        <div className="ml-auto flex items-center gap-2.5">
          {team.is_demo && <Badge tone="info">Demo data</Badge>}
          {config.data && <Badge className="max-[359px]:hidden" tone={config.data.environment === "production" ? "good" : "neutral"}>{label(config.data.environment)}</Badge>}
          <button type="button" onClick={() => setPalette(true)} aria-label="Search pages and actions"
            className="flex h-8 items-center gap-2 rounded-md border bg-card px-2.5 text-sm text-muted-foreground outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring">
            <Search className="size-3.5" aria-hidden />
            <span className="hidden md:inline">Search</span>
            <kbd className="hidden rounded border px-1 font-mono text-[10px] md:inline">Ctrl K</kbd>
          </button>
          <UserMenu />
        </div>
      </header>
      <main id="main" className="mx-auto max-w-[1400px] px-4 py-6 lg:px-6">{children}</main>
      <Palette open={palette} onOpenChange={setPalette} />
    </div>
  );
}
