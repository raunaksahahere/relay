"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useMemo } from "react";

import type { RangeKey } from "@/types/api";

export const RANGES: { key: RangeKey; label: string }[] = [
  { key: "15m", label: "15m" },
  { key: "1h", label: "1h" },
  { key: "24h", label: "24h" },
  { key: "7d", label: "7d" },
  { key: "30d", label: "30d" },
];

/** The address bar can hold anything. */
export const rangeOf = (value: string | null, initial: RangeKey): RangeKey =>
  value === "custom" || RANGES.some((r) => r.key === value) ? (value as RangeKey) : initial;

/** The date range lives in the URL, so a view can be shared or reloaded. */
export function useRange(initial: RangeKey = "24h") {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const range = rangeOf(params.get("range"), initial);
  const start = params.get("start");
  const end = params.get("end");
  const setRange = useCallback(
    (key: RangeKey, from?: Date, to?: Date) => {
      const next = new URLSearchParams(window.location.search);
      next.set("range", key);
      next.delete("start");
      next.delete("end");
      if (key === "custom" && from && to) {
        next.set("start", from.toISOString());
        next.set("end", to.toISOString());
      }
      router.replace(`${pathname}?${next}`, { scroll: false });
    },
    [pathname, router],
  );
  const query = useMemo(() => {
    const q = new URLSearchParams({ range });
    if (range === "custom" && start && end) {
      q.set("start", start);
      q.set("end", end);
    }
    return q.toString();
  }, [range, start, end]);
  // Short windows are watched live; long ones barely move.
  const refetchInterval = range === "15m" || range === "1h" ? 5_000 : 30_000;
  return { range, start, end, setRange, query, refetchInterval };
}
