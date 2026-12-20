import { useState } from 'react';
import type { Api, Row } from '../api';
import { DataTable, fmt } from '../components/DataTable';
import { Notice } from '../components/Notice';
import { errorText, useLoad } from '../hooks';

export function Conflicts({ api }: { api: Api }) {
  const [showResolved, setShowResolved] = useState(false);
  const { data, error, loading, reload } = useLoad((signal) => api.conflicts(showResolved, signal), [api, showResolved]);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const resolve = async (id: string) => {
    setErr(null);
    try {
      await api.resolveConflict(id);
      setMsg('Alert marked as resolved.');
      reload();
    } catch (e) {
      setErr(errorText(e));
    }
  };

  const columns = [
    { key: 'alert_type', label: 'Type' },
    { key: 'product_line', label: 'Product line' },
    { key: 'description', label: 'Description' },
    {
      key: 'affected_urls',
      label: 'Affected URLs',
      render: (r: Row) => (
        <ul className="plain">
          {(Array.isArray(r.affected_urls) ? r.affected_urls : []).map((u) => (
            <li key={String(u)}>
              {/^https?:\/\//.test(String(u)) ? (
                <a href={String(u)} target="_blank" rel="noopener noreferrer">
                  {String(u)}
                </a>
              ) : (
                String(u)
              )}
            </li>
          ))}
        </ul>
      ),
    },
    { key: 'index_version', label: 'Index v' },
    { key: 'created_at', label: 'Created' },
    {
      key: 'action',
      label: 'Action',
      render: (r: Row) =>
        r.resolved ? (
          fmt(true)
        ) : (
          <button type="button" onClick={() => resolve(String(r.alert_id))}>
            Resolve
          </button>
        ),
    },
  ];

  return (
    <section aria-labelledby="conf-h">
      <h2 id="conf-h">Conflict queue</h2>
      <div className="inline-form">
        <label>
          <input type="checkbox" checked={showResolved} onChange={(e) => setShowResolved(e.target.checked)} /> Show resolved alerts
        </label>
        <button type="button" onClick={reload} disabled={loading}>
          Refresh
        </button>
      </div>
      <Notice error={error || err} info={loading ? 'Loading…' : msg} />
      <DataTable caption={showResolved ? 'Resolved conflict alerts' : 'Open conflict alerts'} rows={data?.items ?? []} columns={columns} empty="No conflict alerts." />
    </section>
  );
}
