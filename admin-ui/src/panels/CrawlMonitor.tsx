import { useEffect, useState } from 'react';
import type { Api } from '../api';
import { DataTable, autoColumns } from '../components/DataTable';
import { Notice } from '../components/Notice';
import { errorText, useLoad } from '../hooks';

export function CrawlMonitor({ api }: { api: Api }) {
  const { data, error, loading, reload } = useLoad((signal) => api.crawlStatus(signal), [api]);
  const [maxPages, setMaxPages] = useState('');
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const running = !!data?.crawl_in_progress;

  useEffect(() => {
    if (!running) return;
    const id = setInterval(reload, 10_000);
    return () => clearInterval(id);
  }, [running, reload]);

  const trigger = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr(null);
    try {
      const n = parseInt(maxPages, 10);
      await api.triggerCrawl(n > 0 ? n : undefined);
      setMsg('Full crawl started.');
      reload();
    } catch (e) {
      setErr(errorText(e));
    }
  };

  return (
    <section aria-labelledby="crawl-h">
      <h2 id="crawl-h">Crawl monitor</h2>
      <dl className="stats">
        <div>
          <dt>Active index version</dt>
          <dd>{data?.active_index_version ?? '—'}</dd>
        </div>
        <div>
          <dt>Crawl in progress</dt>
          <dd>{data ? (running ? 'Yes (auto-refreshing)' : 'No') : '—'}</dd>
        </div>
      </dl>
      <form className="inline-form" onSubmit={trigger}>
        <label htmlFor="max-pages">Max pages (optional)</label>
        <input id="max-pages" type="number" min={1} inputMode="numeric" value={maxPages} onChange={(e) => setMaxPages(e.target.value)} />
        <button type="submit" className="primary" disabled={running}>
          Trigger full crawl
        </button>
        <button type="button" onClick={reload} disabled={loading}>
          Refresh
        </button>
      </form>
      <Notice error={error || err} info={loading ? 'Loading…' : msg} />
      <DataTable caption="Recent crawl runs" rows={data?.runs ?? []} columns={autoColumns(data?.runs ?? [], ['error_log'])} empty="No crawl runs yet." />
    </section>
  );
}
