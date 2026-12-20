import { useCallback, useEffect, useRef, useState } from 'react';
import { UnauthorizedError } from './api';

/**
 * Load async panel data with AbortController and monotonic request-id guards
 * so rapid filter, reload, or panel switches cannot overwrite newer results.
 */
export function useLoad<T>(fn: (signal: AbortSignal) => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const reqIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const load = useCallback(fn, deps);

  const reload = useCallback(async () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const id = ++reqIdRef.current;
    setLoading(true);
    try {
      const result = await load(controller.signal);
      if (id !== reqIdRef.current || controller.signal.aborted) return;
      setData(result);
      setError(null);
    } catch (e) {
      if (id !== reqIdRef.current || controller.signal.aborted) return;
      if (e instanceof DOMException && e.name === 'AbortError') return;
      if (!(e instanceof UnauthorizedError)) setError(errorText(e));
    } finally {
      if (id === reqIdRef.current && !controller.signal.aborted) {
        setLoading(false);
      }
    }
  }, [load]);

  useEffect(() => {
    void reload();
    return () => {
      reqIdRef.current++;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, [reload]);

  return { data, error, loading, reload };
}

export const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));
