import { afterEach, describe, expect, it, vi } from 'vitest';
import { streamQuery } from '../src/api';

afterEach(() => vi.unstubAllGlobals());

describe('streamQuery', () => {
  it('makes one request and does not cancel (abort) the body after `done`', async () => {
    const cancel = vi.fn();
    const enc = new TextEncoder();
    let ctrl!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({ start: (c) => void (ctrl = c), cancel });
    const fetchMock = vi.fn(async () => new Response(body));
    vi.stubGlobal('fetch', fetchMock);

    const names: string[] = [];
    const p = streamQuery('http://api.test', { session_id: 's', query: 'q', language_pref: 'en', history: [] }, (n) => names.push(n));
    ctrl.enqueue(enc.encode('event: token\ndata: {"text":"hi"}\n\nevent: do'));
    ctrl.enqueue(enc.encode('ne\ndata: {"turn_id":"t"}\n\n'));
    await p;
    ctrl.close(); // server closes after done
    await new Promise((r) => setTimeout(r, 0));

    expect(names).toEqual(['token', 'done']);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(cancel).not.toHaveBeenCalled();
  });

  it('rejects on an SSE error event', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('event: error\ndata: {"code":"rate_limited","message":"x"}\n\n')));
    await expect(
      streamQuery('http://api.test', { session_id: 's', query: 'q', language_pref: 'en', history: [] }, () => {}),
    ).rejects.toMatchObject({ code: 'rate_limited' });
  });
});
