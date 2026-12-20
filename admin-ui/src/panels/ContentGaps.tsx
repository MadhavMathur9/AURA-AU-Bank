import { useState } from 'react';
import type { Api } from '../api';
import { DataTable } from '../components/DataTable';
import { Notice } from '../components/Notice';
import { useLoad } from '../hooks';

export function ContentGaps({ api }: { api: Api }) {
  const [limit, setLimit] = useState(100);
  const { data, error, loading, reload } = useLoad((signal) => api.contentGaps(limit, signal), [api, limit]);
  const columns = [
    { key: 'created_at', label: 'When' },
    { key: 'redacted_query', label: 'Query (redacted)' },
    { key: 'detected_intent', label: 'Intent' },
    { key: 'top_rerank_score', label: 'Top rerank score' },
    { key: 'trigger_reason', label: 'Reason' },
  ];
  return (
    <section aria-labelledby="gaps-h">
      <h2 id="gaps-h">Content gaps</h2>
      <div className="inline-form">
        <label htmlFor="gap-limit">Rows</label>
        <select id="gap-limit" value={limit} onChange={(e) => setLimit(Number(e.target.value))}>
          {[50, 100, 250, 500].map((n) => (
            <option key={n}>{n}</option>
          ))}
        </select>
        <button type="button" onClick={reload} disabled={loading}>
          Refresh
        </button>
      </div>
      <Notice error={error} info={loading ? 'Loading…' : null} />
      <DataTable caption="Unanswered or negatively rated queries" rows={data?.items ?? []} columns={columns} empty="No content gaps recorded." />
    </section>
  );
}
