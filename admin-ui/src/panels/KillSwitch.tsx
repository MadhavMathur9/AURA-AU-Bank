import { useState } from 'react';
import type { Api } from '../api';
import { Notice } from '../components/Notice';
import { errorText, useLoad } from '../hooks';

export function KillSwitch({ api }: { api: Api }) {
  const { data, error, loading, reload } = useLoad((signal) => api.getKillSwitch(signal), [api]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [confirmingDisable, setConfirmingDisable] = useState(false);
  const enabled = data?.ai_generation_enabled;

  const applyToggle = async (next: boolean) => {
    setConfirmingDisable(false);
    setBusy(true);
    setErr(null);
    try {
      const r = await api.setKillSwitch(next);
      setMsg(`AI generation is now ${r.ai_generation_enabled ? 'enabled' : 'disabled'}.`);
      reload();
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-labelledby="ks-h">
      <h2 id="ks-h">AI generation kill-switch</h2>
      <div className={`kill-state ${enabled === undefined ? '' : enabled ? 'on' : 'off'}`}>
        <span className="kill-label">AI generation</span>
        <strong>{enabled === undefined ? (loading ? 'Loading…' : 'Unknown') : enabled ? 'ENABLED' : 'DISABLED — keyword search only'}</strong>
      </div>
      {enabled && confirmingDisable ? (
        <div
          className="confirm-bar"
          role="group"
          aria-label="Confirm disabling AI generation"
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !busy) setConfirmingDisable(false);
          }}
        >
          <span>Disable AI generation for all customers? The widget will fall back to keyword search only.</span>
          <div className="confirm-actions">
            <button
              type="button"
              className="danger big"
              disabled={busy}
              aria-label="Confirm disable AI generation"
              onClick={() => applyToggle(false)}
            >
              Confirm disable
            </button>
            <button
              type="button"
              className="big"
              disabled={busy}
              aria-label="Cancel disable AI generation"
              onClick={() => setConfirmingDisable(false)}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          className={enabled ? 'danger big' : 'primary big'}
          disabled={busy || enabled === undefined}
          onClick={() => (enabled ? setConfirmingDisable(true) : applyToggle(true))}
        >
          {enabled ? 'Disable AI generation' : 'Enable AI generation'}
        </button>
      )}
      <Notice error={error || err} info={msg} />
    </section>
  );
}
