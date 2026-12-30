"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { isAbortError } from "@/lib/adapter/types";

export interface PollingResource<T> {
  /** Last successful payload. Survives later failures. */
  data: T | null;
  /** Error from the most recent attempt, or null once an attempt succeeds. */
  error: Error | null;
  /** True only before the first payload arrives. */
  isLoading: boolean;
  /** True while a request is in flight, including background polls. */
  isFetching: boolean;
  /** True when `data` is held over from before the current error. */
  isStale: boolean;
  /** Epoch millis of the last success, for the header's refresh clock. */
  lastUpdatedAt: number | null;
  refresh: () => void;
}

export interface PollingOptions<T> {
  /** Receives an AbortSignal; must forward it so stale requests are cancelled. */
  fetcher: (signal: AbortSignal) => Promise<T>;
  /** Re-runs the fetch whenever this changes. Serialise inputs into it. */
  fetchKey: string;
  intervalMs: number;
  /** When false, no request is issued and no timer runs. */
  enabled?: boolean;
  /** Preserve the previous payload reference when a fresh response is equivalent. */
  isEqual?: (previous: T, next: T) => boolean;
}

type Trigger = "key" | "poll" | "manual";

/**
 * Polls one read-only resource.
 *
 * - Polls never overlap. A tick that lands while a request is in flight is
 *   dropped, so a slow API cannot pile up requests.
 * - Hidden documents suspend the timer. Returning refreshes immediately when
 *   automatic polling is enabled.
 * - Superseded requests are aborted, so a late response can never overwrite a
 *   newer one.
 * - A failure keeps the last good payload and reports it as stale. Operators
 *   lose the connection, not the incident they were reading.
 */
export function usePollingResource<T>({
  fetcher,
  fetchKey,
  intervalMs,
  enabled = true,
  isEqual,
}: PollingOptions<T>): PollingResource<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [isFetching, setIsFetching] = useState(false);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<number | null>(null);

  const controllerRef = useRef<AbortController | null>(null);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const intervalRef = useRef(intervalMs);
  intervalRef.current = intervalMs;
  const isEqualRef = useRef(isEqual);
  isEqualRef.current = isEqual;

  const execute = useCallback(async (trigger: Trigger) => {
    if (controllerRef.current) {
      // A poll tick must never queue behind an in-flight request; an explicit
      // refresh or a key change supersedes it instead.
      if (trigger === "poll") return;
      controllerRef.current.abort();
    }

    const controller = new AbortController();
    controllerRef.current = controller;
    setIsFetching(true);

    try {
      const result = await fetcherRef.current(controller.signal);
      if (controller.signal.aborted) return;
      const compare = isEqualRef.current;
      setData((previous) => previous !== null && compare?.(previous, result) ? previous : result);
      setError(null);
      setLastUpdatedAt(Date.now());
    } catch (caught) {
      if (controller.signal.aborted || isAbortError(caught)) return;
      setError(caught instanceof Error ? caught : new Error(String(caught)));
    } finally {
      // Only the request that is still current may clear the in-flight flag;
      // an aborted predecessor settling later must not unblock the new one.
      if (controllerRef.current === controller) {
        controllerRef.current = null;
        setIsFetching(false);
      }
    }
  }, []);

  useEffect(() => {
    if (enabled && (!document.hidden || intervalRef.current <= 0)) void execute("key");
    return () => {
      controllerRef.current?.abort();
      controllerRef.current = null;
      setIsFetching(false);
    };
  }, [fetchKey, enabled, execute]);

  useEffect(() => {
    if (!enabled || intervalMs <= 0) return;
    let timer: ReturnType<typeof setInterval> | undefined;
    const startTimer = () => {
      timer = setInterval(() => {
        if (!document.hidden) void execute("poll");
      }, intervalMs);
    };
    const onVisibilityChange = () => {
      clearInterval(timer);
      if (document.hidden) return;
      void execute("key");
      startTimer();
    };
    if (!document.hidden) startTimer();
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [enabled, intervalMs, execute, fetchKey]);

  const refresh = useCallback(() => {
    if (enabled) void execute("manual");
  }, [enabled, execute]);

  return {
    data,
    error,
    isLoading: data === null && error === null,
    isFetching,
    isStale: data !== null && error !== null,
    lastUpdatedAt,
    refresh,
  };
}
