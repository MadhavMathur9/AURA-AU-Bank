import { afterEach, describe, expect, it, vi } from 'vitest';
import { createApi, UnauthorizedError } from '../src/api';

afterEach(() => vi.unstubAllGlobals());

describe('admin api client', () => {
  it('sends the bearer token and JSON body', async () => {
    const fetchMock = vi.fn(async () => Response.json({ ai_generation_enabled: false }));
    vi.stubGlobal('fetch', fetchMock);
    const api = createApi('tok', () => {}, 'http://api.test');
    await expect(api.setKillSwitch(false)).resolves.toEqual({ ai_generation_enabled: false });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('http://api.test/v1/admin/kill-switch');
    expect(init.method).toBe('PUT');
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer tok');
    expect(JSON.parse(String(init.body))).toEqual({ ai_generation_enabled: false });
  });

  it('calls onUnauthorized on 401 and surfaces detail messages otherwise', async () => {
    const onUnauthorized = vi.fn();
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })));
    const api = createApi('bad', onUnauthorized, 'http://api.test');
    await expect(api.crawlStatus()).rejects.toBeInstanceOf(UnauthorizedError);
    expect(onUnauthorized).toHaveBeenCalledOnce();

    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'a crawl is already running' }, { status: 409 })));
    await expect(api.triggerCrawl()).rejects.toThrow('a crawl is already running');
  });
});
