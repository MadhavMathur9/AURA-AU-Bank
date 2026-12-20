import { useState } from 'react';
import type { Api, Row } from '../api';
import { DataTable } from '../components/DataTable';
import { Notice } from '../components/Notice';
import { errorText, useLoad } from '../hooks';

const ROLLBACKABLE = ['archived', 'rolled_back'];

export function IndexVersions({ api }: { api: Api }) {
  const { data, error, loading, reload } = useLoad((signal) => api.crawlStatus(signal), [api]);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmTarget, setConfirmTarget] = useState<'previous' | number | null>(null);

  const executeRollback = async (target?: number) => {
    setConfirmTarget(null);
    setBusy(true);
    setErr(null);
    try {
      const r = await api.rollback(target);
      setMsg(`Active index is now v${r.active_index_version} (was v${r.previous ?? '—'}).`);
      reload();
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const columns = [
    { key: 'version_id', label: 'Version' },
    { key: 'status', label: 'Status' },
    { key: 'documents', label: 'Documents' },
    { key: 'chunks', label: 'Chunks' },
    { key: 'created_at', label: 'Created' },
    { key: 'activated_at', label: 'Activated' },
    { key: 'notes', label: 'Notes' },
    {
      key: 'action',
      label: 'Action',
      render: (r: Row) => {
        if (!ROLLBACKABLE.includes(String(r.status))) return null;
        const vid = Number(r.version_id);
        if (confirmTarget === vid) {
          return (
            <span
              className="inline-confirm"
              role="group"
              aria-label={`Confirm activation of version ${vid}`}
              onKeyDown={(e) => {
                if (e.key === 'Escape' && !busy) setConfirmTarget(null);
              }}
            >
              <button
                type="button"
                className="danger"
                disabled={busy}
                aria-label={`Confirm activate version ${vid}`}
                onClick={() => executeRollback(vid)}
              >
                Confirm
              </button>
              <button
                type="button"
                disabled={busy}
                aria-label={`Cancel activate version ${vid}`}
                onClick={() => setConfirmTarget(null)}
              >
                Cancel
              </button>
            </span>
          );
        }
        return (
          <button type="button" disabled={busy} onClick={() => setConfirmTarget(vid)}>
            Activate v{String(r.version_id)}
          </button>
        );
      },
    },
  ];

  return (
    <section aria-labelledby="ver-h">
      <h2 id="ver-h">Index versions</h2>
      <p>
        Active version: <strong>{data?.active_index_version ?? '—'}</strong>
      </p>
      <div className="inline-form">
        {confirmTarget !== 'previous' && (
          <button type="button" className="danger" disabled={busy || loading} onClick={() => setConfirmTarget('previous')}>
            Roll back to previous version
          </button>
        )}
        <button
          type="button"
          onClick={() => {
            setConfirmTarget(null);
            reload();
          }}
          disabled={loading}
        >
          Refresh
        </button>
      </div>
      {confirmTarget === 'previous' && (
        <div
          className="confirm-bar"
          role="group"
          aria-label="Confirm roll back to previous version"
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !busy) setConfirmTarget(null);
          }}
        >
          <span>Activate the previous archived version? Live answers will switch to this index immediately.</span>
          <div className="confirm-actions">
            <button
              type="button"
              className="danger"
              disabled={busy}
              aria-label="Confirm roll back to previous version"
              onClick={() => executeRollback()}
            >
              Confirm rollback
            </button>
            <button
              type="button"
              disabled={busy}
              aria-label="Cancel roll back to previous version"
              onClick={() => setConfirmTarget(null)}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      <Notice error={error || err} info={loading ? 'Loading…' : msg} />
      <DataTable caption="Index versions (newest first)" rows={data?.versions ?? []} columns={columns} />
    </section>
  );
}
