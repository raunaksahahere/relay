"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { replaySchedule } from "@/lib/topology";
import type { TimelineStep } from "@/types/api";

/** Plays a recorded trace step by step. */
export function useReplay() {
  const [steps, setSteps] = useState<TimelineStep[] | null>(null);
  const [shown, setShown] = useState(0);
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  const stop = useCallback(() => {
    timers.current.forEach(clearTimeout);
    timers.current = [];
    setSteps(null);
    setShown(0);
  }, []);
  const play = useCallback((trace: TimelineStep[]) => {
    timers.current.forEach(clearTimeout);
    setSteps(trace);
    setShown(0);
    timers.current = replaySchedule(trace).map((at, i) => setTimeout(() => setShown(i + 1), at));
  }, []);
  useEffect(() => () => timers.current.forEach(clearTimeout), []);
  return { steps, shown, visible: steps?.slice(0, shown) ?? null, playing: !!steps && shown < steps.length, play, stop };
}
