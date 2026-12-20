export const API_BASE = (import.meta.env.VITE_API_BASE || 'http://127.0.0.1:8000').replace(/\/+$/, '');

export class UnauthorizedError extends Error {
  constructor() {
    super('Unauthorized');
  }
}

export type Row = Record<string, unknown>;

export interface CrawlStatus {
  active_index_version: number | null;
  crawl_in_progress?: boolean;
  versions: Row[];
  runs: Row[];
}

export interface ReindexResult {
  status: string;
  url: string;
  doc_id: string | null;
  chunks: number;
  elapsed_ms: number;
  cache_invalidated: number;
}

export function createApi(token: string, onUnauthorized: () => void, base = API_BASE) {
  async function req<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
    const res = await fetch(base + path, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      ...(signal ? { signal } : {}),
    });
    if (res.status === 401) {
      onUnauthorized();
      throw new UnauthorizedError();
    }
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        if (j?.detail) msg = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
      } catch {
        /* non-JSON body */
      }
      throw new Error(msg);
    }
    return res.json() as Promise<T>;
  }

  return {
    crawlStatus: (signal?: AbortSignal) => req<CrawlStatus>('GET', '/v1/admin/crawl/status', undefined, signal),
    triggerCrawl: (max_pages?: number) => req<{ status: string }>('POST', '/v1/admin/crawl/trigger', max_pages ? { max_pages } : {}),
    reindexUrl: (url: string) => req<ReindexResult>('POST', '/v1/admin/reindex-url', { url }),
    rollback: (target_version?: number) =>
      req<{ active_index_version: number; previous: number | null }>(
        'POST',
        '/v1/admin/index/rollback',
        target_version != null ? { target_version } : {},
      ),
    getKillSwitch: (signal?: AbortSignal) => req<{ ai_generation_enabled: boolean }>('GET', '/v1/admin/kill-switch', undefined, signal),
    setKillSwitch: (ai_generation_enabled: boolean) =>
      req<{ ai_generation_enabled: boolean }>('PUT', '/v1/admin/kill-switch', { ai_generation_enabled }),
    contentGaps: (limit = 100, signal?: AbortSignal) => req<{ items: Row[] }>('GET', `/v1/admin/content-gaps?limit=${limit}`, undefined, signal),
    conflicts: (resolved = false, signal?: AbortSignal) => req<{ items: Row[] }>('GET', `/v1/admin/conflicts?resolved=${resolved}`, undefined, signal),
    resolveConflict: (id: string) => req<{ ok: boolean }>('POST', `/v1/admin/conflicts/${encodeURIComponent(id)}/resolve`),
  };
}

export type Api = ReturnType<typeof createApi>;
