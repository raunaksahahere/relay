"use client";

import { useEffect, useEffectEvent, useState } from "react";

/** Server-sent events. EventSource reconnects by itself and resumes after the last event. */
export function useEvents<T>(path: string | null, onEvent: (event: T) => void): boolean {
  const [connected, setConnected] = useState(false);
  const handle = useEffectEvent(onEvent);
  useEffect(() => {
    if (!path) return;
    const source = new EventSource(`/api${path}`);
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false);
    source.onmessage = (message) => handle(JSON.parse(message.data) as T);
    return () => {
      source.close();
      setConnected(false);
    };
  }, [path]);
  return connected;
}
