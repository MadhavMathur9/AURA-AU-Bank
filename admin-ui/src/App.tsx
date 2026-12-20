import { useMemo, useState } from 'react';
import { createApi } from './api';
import { Login } from './Login';
import { Conflicts } from './panels/Conflicts';
import { ContentGaps } from './panels/ContentGaps';
import { CrawlMonitor } from './panels/CrawlMonitor';
import { IndexVersions } from './panels/IndexVersions';
import { KillSwitch } from './panels/KillSwitch';
import { ReindexUrl } from './panels/ReindexUrl';

const PANELS = {
  crawl: { label: 'Crawl monitor', C: CrawlMonitor },
  versions: { label: 'Index versions', C: IndexVersions },
  reindex: { label: 'Re-index URL', C: ReindexUrl },
  kill: { label: 'Kill-switch', C: KillSwitch },
  conflicts: { label: 'Conflict queue', C: Conflicts },
  gaps: { label: 'Content gaps', C: ContentGaps },
} as const;
type PanelId = keyof typeof PANELS;

export function App() {
  const [token, setToken] = useState<string | null>(null);
  const [expired, setExpired] = useState(false);
  const [panel, setPanel] = useState<PanelId>('crawl');
  const api = useMemo(
    () =>
      token
        ? createApi(token, () => {
            setToken(null);
            setExpired(true);
          })
        : null,
    [token],
  );

  if (!api)
    return (
      <Login
        expired={expired}
        onLogin={(_, t) => {
          setExpired(false);
          setToken(t);
        }}
      />
    );

  const { C } = PANELS[panel];
  return (
    <div className="shell">
      <header className="top">
        <h1>AURA Admin</h1>
        <button type="button" onClick={() => setToken(null)}>
          Sign out
        </button>
      </header>
      <nav aria-label="Admin sections">
        <ul>
          {(Object.keys(PANELS) as PanelId[]).map((id) => (
            <li key={id}>
              <button type="button" aria-current={panel === id ? 'page' : undefined} onClick={() => setPanel(id)}>
                {PANELS[id].label}
              </button>
            </li>
          ))}
        </ul>
      </nav>
      <main>
        <C key={panel} api={api} />
      </main>
    </div>
  );
}
