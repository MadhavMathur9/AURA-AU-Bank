import { useState } from 'react';
import { API_BASE, createApi, UnauthorizedError, type Api } from './api';
import { errorText } from './hooks';

const DEMO_TOKEN = (import.meta.env.VITE_DEMO_TOKEN || '').trim();

export function Login({ onLogin, expired }: { onLogin(api: Api, token: string): void; expired: boolean }) {
  const [token, setToken] = useState('');
  const [err, setErr] = useState<string | null>(expired ? 'Your session expired or the token was rejected. Please sign in again.' : null);
  const [busy, setBusy] = useState(false);

  const signInWith = async (rawToken: string) => {
    setBusy(true);
    setErr(null);
    let unauthorized = false;
    const t = rawToken.trim();
    const api = createApi(t, () => (unauthorized = true));
    try {
      await api.getKillSwitch();
      onLogin(api, t);
    } catch (e) {
      setErr(unauthorized || e instanceof UnauthorizedError ? 'Token rejected (401).' : `Could not reach API: ${errorText(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    await signInWith(token);
  };

  return (
    <main className="login">
      <h1>AURA Admin</h1>
      <form className="stack-form" onSubmit={submit}>
        <label htmlFor="token">Bearer token</label>
        <input
          id="token"
          type="password"
          autoComplete="off"
          required
          aria-describedby="token-help"
          value={token}
          onChange={(e) => setToken(e.target.value)}
        />
        <small id="token-help">
          Paste a Cognito JWT or the dev token. It is kept in memory only. API: <code>{API_BASE}</code>
        </small>
        <button type="submit" className="primary" disabled={busy || !token.trim()}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
        {DEMO_TOKEN && (
          <div className="stack-form" style={{ marginTop: '0.75rem', paddingTop: '0.75rem', borderTop: '1px solid #e5dfec' }}>
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                setToken(DEMO_TOKEN);
                void signInWith(DEMO_TOKEN);
              }}
            >
              Use Judge Demo Token &amp; Sign in
            </button>
            <small>
              Enabled intentionally on this hackathon demo so judges can test the Kill-Switch, Conflict Queue, and Blue/Green index versions without Cognito setup. Staging and production strictly enforce Cognito JWTs.
            </small>
          </div>
        )}
        {err && (
          <p className="notice error" role="alert">
            {err}
          </p>
        )}
      </form>
    </main>
  );
}
