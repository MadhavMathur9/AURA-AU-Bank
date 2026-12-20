import { useEffect, useRef, useState } from 'react';
import type { Api, ReindexResult } from '../api';
import { Notice } from '../components/Notice';
import { errorText } from '../hooks';

export function ReindexUrl({ api }: { api: Api }) {
  const [url, setUrl] = useState('');
  const [result, setResult] = useState<(ReindexResult & { roundtrip_ms: number }) | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [elapsed, setElapsed] = useState<number | null>(null);
  const timer = useRef<number>(undefined);

  useEffect(() => () => clearInterval(timer.current), []);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr(null);
    setResult(null);
    const t0 = performance.now();
    setElapsed(0);
    timer.current = window.setInterval(() => setElapsed(performance.now() - t0), 100);
    try {
      const r = await api.reindexUrl(url.trim());
      setResult({ ...r, roundtrip_ms: Math.round(performance.now() - t0) });
    } catch (e) {
      setErr(errorText(e));
    } finally {
      clearInterval(timer.current);
      setElapsed(null);
    }
  };

  return (
    <section aria-labelledby="reindex-h">
      <h2 id="reindex-h">Re-index a single URL</h2>
      <form className="stack-form" onSubmit={submit}>
        <label htmlFor="reindex-url">Page URL</label>
        <input
          id="reindex-url"
          type="url"
          required
          placeholder="https://www.au.bank.in/…"
          aria-describedby="reindex-help"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
        />
        <small id="reindex-help">Only allow-listed AU Bank domains are accepted.</small>
        <button type="submit" className="primary" disabled={elapsed !== null}>
          {elapsed !== null ? `Re-indexing… ${(elapsed / 1000).toFixed(1)} s` : 'Re-index URL'}
        </button>
      </form>
      <Notice error={err} info={result ? `Re-index ${result.status} in ${result.elapsed_ms} ms.` : null} />
      {result && (
        <dl className="stats">
          {(
            [
              ['Status', result.status],
              ['Document', result.doc_id ?? '—'],
              ['Chunks', result.chunks],
              ['Server elapsed', `${result.elapsed_ms} ms`],
              ['Round-trip', `${result.roundtrip_ms} ms`],
              ['Cache entries invalidated', result.cache_invalidated],
            ] as const
          ).map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>{String(v)}</dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}
