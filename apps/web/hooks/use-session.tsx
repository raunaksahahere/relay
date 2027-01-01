"use client";

import { type UseQueryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, use, useCallback, useMemo, useState, useSyncExternalStore } from "react";
import { toast } from "sonner";

import { ApiError, api, errorMessage, setCsrfToken } from "@/lib/api";
import type { Me, Permission, PublicConfig, Team } from "@/types/api";

export function useMe() {
  return useQuery({
    queryKey: ["me"],
    queryFn: async ({ signal }) => {
      const me = await api<Me>("/auth/me", { signal });
      setCsrfToken(me.csrf_token);
      return me;
    },
    retry: (failures, error) => !(error instanceof ApiError && error.status === 401) && failures < 2,
    staleTime: 60_000,
  });
}

export function useConfig() {
  return useQuery({
    queryKey: ["config"],
    queryFn: ({ signal }) => api<PublicConfig>("/config", { signal }),
    staleTime: Infinity,
  });
}

interface TeamState {
  me: Me;
  team: Team;
  switchTeam: (id: string) => void;
  can: (permission: Permission) => boolean;
}

const TeamContext = createContext<TeamState | null>(null);
const STORAGE = "relay:team";
const noop = () => () => {};

/** Resolves the current team. Renders nothing until the team is known. */
export function TeamProvider({
  me,
  fallback,
  children,
}: {
  me: Me;
  fallback: (error: unknown) => React.ReactNode;
  children: React.ReactNode;
}) {
  const stored = useSyncExternalStore(noop, () => localStorage.getItem(STORAGE), () => null);
  const [chosen, setChosen] = useState<string | null>(null);
  const wanted = chosen ?? stored;
  const teamId = me.teams.find((t) => t.id === wanted)?.id ?? me.teams[0]?.id;
  const team = useQuery({
    queryKey: ["team", teamId, ""],
    queryFn: ({ signal }) => api<Team>(`/teams/${teamId}`, { signal }),
    enabled: !!teamId,
  });
  const switchTeam = useCallback((id: string) => {
    localStorage.setItem(STORAGE, id);
    setChosen(id);
  }, []);
  const value = useMemo<TeamState | null>(
    () =>
      team.data
        ? { me, team: team.data, switchTeam, can: (p) => team.data.permissions.includes(p) }
        : null,
    [me, team.data, switchTeam],
  );
  if (!value) return fallback(team.error);
  // Keyed by team: a draft or an open dialog must not follow into another one.
  return <TeamContext key={value.team.id} value={value}>{children}</TeamContext>;
}

export function useTeam(): TeamState {
  const value = use(TeamContext);
  if (!value) throw new Error("useTeam must be used inside the dashboard");
  return value;
}

/** Reads a team-scoped endpoint. The path is the cache key. */
export function useTeamQuery<T>(
  path: string,
  options: Partial<Pick<UseQueryOptions<T>, "enabled" | "refetchInterval" | "placeholderData" | "staleTime">> = {},
) {
  const { team } = useTeam();
  return useQuery<T>({
    queryKey: ["team", team.id, path],
    queryFn: ({ signal }) => api<T>(`/teams/${team.id}${path}`, { signal }),
    ...options,
  });
}

interface Change<V> {
  /** GET is for something fetched once, on a click. */
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  path: string | ((variables: V) => string);
  body?: (variables: V) => unknown;
  /** Toast text on success. */
  success?: string | ((variables: V) => string);
  /** Path prefixes to refetch; everything of the team by default. */
  refresh?: string[];
  onError?: (error: unknown) => void;
}

/** Writes to a team-scoped endpoint, then refreshes what may have changed. */
export function useTeamMutation<V = void, R = unknown>({
  method = "POST", path, body, success, refresh, onError,
}: Change<V>) {
  const { team } = useTeam();
  const client = useQueryClient();
  return useMutation<R, unknown, V>({
    mutationFn: (variables) =>
      api<R>(`/teams/${team.id}${typeof path === "function" ? path(variables) : path}`, {
        method,
        body: body?.(variables),
      }),
    onSuccess: async (_, variables) => {
      if (success) toast.success(typeof success === "function" ? success(variables) : success);
      await client.invalidateQueries({
        predicate: ({ queryKey: [scope, id, key] }) =>
          scope === "team" && id === team.id &&
          (!refresh || refresh.some((r) => typeof key === "string" && key.startsWith(r))),
      });
    },
    onError: (error) => (onError ? onError(error) : toast.error(errorMessage(error))),
  });
}
