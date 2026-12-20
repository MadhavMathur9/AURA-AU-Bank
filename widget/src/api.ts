import { SSEParser } from './sse';
import type { Lang, WidgetConfig } from './types';

export class ApiError extends Error {
  constructor(public code: string, message = code) {
    super(message);
  }
}

const json = { 'Content-Type': 'application/json' };

async function check(res: Response): Promise<Response> {
  if (res.ok) return res;
  let code = `http_${res.status}`;
  try {
    const b = await res.json();
    code = b?.code || b?.error?.code || b?.detail?.code || code;
  } catch {
    /* non-JSON error body */
  }
  throw new ApiError(String(code));
}

export interface QueryBody {
  session_id: string;
  query: string;
  language_pref: Lang;
  history: { role: 'user' | 'assistant'; content: string }[];
}

/** POST /v1/query and dispatch parsed SSE events. Resolves after `done`; rejects on `error`/network failure. */
export async function streamQuery(
  apiBase: string,
  body: QueryBody,
  onEvent: (name: string, data: any) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await check(
    await fetch(`${apiBase}/v1/query`, {
      method: 'POST',
      headers: { ...json, Accept: 'text/event-stream' },
      body: JSON.stringify(body),
      credentials: 'omit',
      signal,
    }),
  );
  if (!res.body) throw new ApiError('no_stream');
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  const parser = new SSEParser();
  const handle = (evs: { event: string; data: string }[]) => {
    for (const ev of evs) {
      let data: any;
      try {
        data = JSON.parse(ev.data);
      } catch {
        continue;
      }
      if (ev.event === 'error') throw new ApiError(String(data?.code || 'error'), String(data?.message || ''));
      onEvent(ev.event, data);
      if (ev.event === 'done') return true;
    }
    return false;
  };
  let finished = false;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) {
        finished = true;
        break;
      }
      if (handle(parser.push(dec.decode(value, { stream: true })))) {
        finished = true;
        // Let the server close the stream itself; cancelling here would abort the request (ERR_ABORTED).
        void (async () => {
          try {
            while (!(await reader.read()).done);
          } catch {
            /* ignore */
          }
        })();
        return;
      }
    }
    if (handle(parser.push(dec.decode()).concat(parser.flush()))) return;
    throw new ApiError('stream_incomplete');
  } finally {
    if (!finished) reader.cancel().catch(() => {});
  }
}

export async function fetchConfig(apiBase: string, signal?: AbortSignal): Promise<WidgetConfig> {
  const res = await check(await fetch(`${apiBase}/v1/widget-config`, { credentials: 'omit', signal }));
  return res.json();
}

export async function sendFeedback(apiBase: string, turn_id: string, helpful: boolean, reason?: string) {
  const body = JSON.stringify(reason ? { turn_id, helpful, reason: reason.slice(0, 200) } : { turn_id, helpful });
  await check(await fetch(`${apiBase}/v1/feedback`, { method: 'POST', headers: json, body, credentials: 'omit' }));
}

export async function transcribe(
  apiBase: string,
  audio: Blob,
  signal?: AbortSignal,
): Promise<{ transcript: string; detected_language: string; pii_masked: boolean }> {
  const fd = new FormData();
  fd.append('audio', audio, audio.type.includes('mp4') ? 'speech.mp4' : 'speech.webm');
  const res = await check(
    await fetch(`${apiBase}/v1/voice/transcribe`, { method: 'POST', body: fd, credentials: 'omit', signal }),
  );
  return res.json();
}

export interface AssistantEvents {
  au_ai_citation_clicked: { turn_id: string | null; index: number; url: string };
  au_ai_escalated: { turn_id: string | null; route: string | null };
  au_ai_language_switched: { from: Lang; to: Lang };
}

const FIELDS: { [K in keyof AssistantEvents]: (keyof AssistantEvents[K])[] } = {
  au_ai_citation_clicked: ['turn_id', 'index', 'url'],
  au_ai_escalated: ['turn_id', 'route'],
  au_ai_language_switched: ['from', 'to'],
};

function structural(v: unknown): unknown {
  if (typeof v === 'number' || typeof v === 'boolean' || v == null) return v ?? null;
  const s = String(v);
  if (/^https?:\/\//i.test(s)) {
    try {
      const u = new URL(s);
      return u.origin + u.pathname; // drop query/fragment
    } catch {
      return null;
    }
  }
  // ids, routes and language codes only
  return /^[\w.:-]{1,64}$/.test(s) ? s : null;
}

/** Dispatch a privacy-safe analytics event on the host: whitelisted structural fields only, never user text. */
export function emit<K extends keyof AssistantEvents>(host: EventTarget, name: K, detail: AssistantEvents[K]) {
  const safe: Record<string, unknown> = {};
  for (const k of FIELDS[name]) safe[k as string] = structural(detail[k]);
  host.dispatchEvent(new CustomEvent(name, { detail: Object.freeze(safe), bubbles: true, composed: true }));
}
