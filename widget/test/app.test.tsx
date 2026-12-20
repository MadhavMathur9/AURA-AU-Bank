import { render } from 'preact';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { App } from '../src/App';
import { strings } from '../src/i18n';

const t = strings('en');

const sse = (frames: [string, unknown][]) =>
  new ReadableStream<Uint8Array>({
    start(c) {
      const enc = new TextEncoder();
      c.enqueue(enc.encode(frames.map(([e, d]) => `event: ${e}\ndata: ${JSON.stringify(d)}\n\n`).join('')));
      c.close();
    },
  });

beforeAll(() => {
  Element.prototype.getClientRects = function () {
    return [{}] as unknown as DOMRectList;
  };
});

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe('App', () => {
  it('applies branding CSS variables, renders title/logo, and separates live regions', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/v1/widget-config'))
          return Response.json({
            config_version: 2,
            branding: { primary: '#112233', accent: '#ff5500', title: 'AU Custom', logo_text: 'AC' },
            starter_chips: [],
            ai_generation_enabled: true,
            support_links: [{ label: 'Help', url: 'https://www.au.bank.in/help' }],
          });
        return Response.json({ ok: true });
      }),
    );

    const host = document.createElement('div');
    const sibling = document.createElement('main');
    const hiddenSibling = document.createElement('aside');
    hiddenSibling.setAttribute('aria-hidden', 'false');
    document.body.append(sibling, hiddenSibling, host);

    const onClose = vi.fn();
    render(
      <App
        host={host}
        apiBase="http://api.test"
        lang="en"
        sessionId="s1"
        open={true}
        requestId={1}
        onClose={onClose}
      />,
      host,
    );

    await vi.waitFor(() => {
      expect(host.querySelector('#au-title')?.textContent).toBe('AU Custom');
      expect(host.style.getPropertyValue('--au-purple')).toBe('#112233');
    });
    expect(host.querySelector('.logo')?.textContent).toBe('AC');
    expect(host.style.getPropertyValue('--au-orange')).toBe('#ff5500');
    const drawer = host.querySelector<HTMLElement>('.drawer')!;
    expect(drawer.style.getPropertyValue('--au-purple')).toBe('#112233');
    expect(drawer.style.getPropertyValue('--au-orange')).toBe('#ff5500');

    // Live regions: .log is off so tokens aren't shouted; footer status is polite
    expect(host.querySelector('.log')?.getAttribute('aria-live')).toBe('off');
    expect(host.querySelector('.ft [role="status"]')?.getAttribute('aria-live')).toBe('polite');

    // Host siblings marked aria-hidden while modal is open
    expect(sibling.getAttribute('aria-hidden')).toBe('true');
    expect(hiddenSibling.getAttribute('aria-hidden')).toBe('true');

    // Unmount restores previous aria-hidden attributes
    render(null, host);
    await vi.waitFor(() => {
      expect(sibling.getAttribute('aria-hidden')).toBeNull();
      expect(hiddenSibling.getAttribute('aria-hidden')).toBe('false');
    });
  });

  it('traps Tab/Shift+Tab focus, redirects stray focus, and handles document Escape', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ config_version: 1, starter_chips: [], ai_generation_enabled: true, support_links: [] })));
    const outside = document.createElement('button');
    outside.textContent = 'Outside';
    const host = document.createElement('div');
    document.body.append(outside, host);

    const onClose = vi.fn();
    render(
      <App host={host} apiBase="http://api.test" lang="en" sessionId="s1" open={true} requestId={1} onClose={onClose} />,
      host,
    );

    const dialog = host.querySelector<HTMLElement>('[role="dialog"]')!;
    await vi.waitFor(() => expect(document.activeElement).toBe(dialog.querySelector('textarea')));
    const first = dialog.querySelector<HTMLElement>('.langs button')!;
    const last = dialog.querySelector<HTMLElement>('a.escalate')!;

    last.focus();
    expect(document.activeElement).toBe(last);
    dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }));
    expect(document.activeElement).toBe(first);

    dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true }));
    expect(document.activeElement).toBe(last);

    // Focus landing outside dialog is pulled back inside
    outside.focus();
    expect(dialog.contains(document.activeElement)).toBe(true);

    // Escape dispatched on document closes dialog
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it('auto-scrolls .log on messages/tokens and routes voice errors to role="alert"', async () => {
    vi.stubGlobal(
      'navigator',
      {
        mediaDevices: {
          getUserMedia: vi.fn(async () => {
            throw new Error('blocked');
          }),
        },
      },
    );
    vi.stubGlobal('MediaRecorder', class {});
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/v1/widget-config'))
          return Response.json({ config_version: 1, starter_chips: [], ai_generation_enabled: true, support_links: [] });
        if (url.endsWith('/v1/query'))
          return new Response(
            sse([
              ['meta', { turn_id: 't1', route: 'SINGLE_INFO', detected_language: 'en', cache_hit: false, pii_warning: null, ai_generation_enabled: true }],
              ['token', { text: 'Hello from AU-Guide' }],
              ['done', { turn_id: 't1', latency_ms: 5, refusal: false, grounded: true }],
            ]),
          );
        return Response.json({ ok: true });
      }),
    );

    const host = document.createElement('div');
    document.body.append(host);
    render(
      <App
        host={host}
        apiBase="http://api.test"
        lang="en"
        sessionId="s1"
        open={true}
        initialQuery="Savings rate?"
        requestId={1}
        onClose={vi.fn()}
      />,
      host,
    );

    const log = host.querySelector<HTMLDivElement>('.log')!;
    Object.defineProperty(log, 'scrollHeight', { value: 420, configurable: true });
    Object.defineProperty(log, 'clientHeight', { value: 200, configurable: true });

    await vi.waitFor(() => expect(host.querySelector('.md')?.textContent).toContain('Hello from AU-Guide'));
    expect(log.scrollTop).toBe(420);
    expect(host.querySelector('.ft [role="status"]')?.textContent).toBe(t.answerReady);

    // Voice permission failure renders in role="alert"
    host.querySelector<HTMLButtonElement>('button.mic')!.click();
    await vi.waitFor(() => expect(host.querySelector('.voice-err[role="alert"]')?.textContent).toBe(t.micDenied));
  });
});
