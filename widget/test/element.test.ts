import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { emit } from '../src/api';
import '../src/index';

const SECRET = 'my secret query about account 9876543210';

const sse = (frames: [string, unknown][]) =>
  new ReadableStream<Uint8Array>({
    start(c) {
      const enc = new TextEncoder();
      const text = frames.map(([e, d]) => `event: ${e}\ndata: ${JSON.stringify(d)}\n\n`).join('');
      // deliberately split mid-frame
      c.enqueue(enc.encode(text.slice(0, 37)));
      c.enqueue(enc.encode(text.slice(37)));
      c.close();
    },
  });

function mockFetch() {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/v1/widget-config'))
      return Response.json({
        config_version: 1,
        starter_chips: [{ label: 'Savings rates', query: 'savings account interest rate' }],
        ai_generation_enabled: true,
        support_links: [{ label: 'Contact', url: 'https://www.au.bank.in/contact-us' }],
        disclaimer: 'AI generated. Verify on official pages.',
      });
    if (url.endsWith('/v1/query')) {
      expect(init?.credentials).toBe('omit');
      return new Response(
        sse([
          ['meta', { turn_id: 'turn-1', route: 'SINGLE_INFO', detected_language: 'en', cache_hit: false, pii_warning: 'Please do not share account numbers.', ai_generation_enabled: true }],
          ['token', { text: 'Rates are **7%** [1].\n\n| Tenure | Rate |\n|---|---|\n| 1y | 7% |' }],
          ['citation', { index: 1, chunk_id: 'c1', url: 'https://www.au.bank.in/rates?utm=x#frag', title: 'Rates', heading_path: ['Deposits', 'FD'], effective_date: '2026-01-01' }],
          ['chips', { kind: 'suitability', chips: [{ id: 'a', label: 'Compare FD', query: 'compare fd' }] }],
          ['done', { turn_id: 'turn-1', latency_ms: 10, refusal: false, grounded: true }],
        ]),
        { headers: { 'Content-Type': 'text/event-stream' } },
      );
    }
    return Response.json({ ok: true });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

beforeAll(() => {
  // jsdom lacks layout; treat every element as visible for the focus trap.
  Element.prototype.getClientRects = function () {
    return [{}] as unknown as DOMRectList;
  };
});

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe('<au-ai-assistant>', () => {
  it('registers the custom element and renders into an open shadow root', () => {
    const Ctor = customElements.get('au-ai-assistant');
    expect(Ctor).toBeTruthy();
    const el = document.createElement('au-ai-assistant');
    el.setAttribute('api-base', 'http://api.test/');
    document.body.append(el);
    expect(el).toBeInstanceOf(Ctor!);
    expect(el.shadowRoot).toBeTruthy();
    expect(el.shadowRoot!.mode).toBe('open');
    expect(el.shadowRoot!.querySelector('form[role="search"] input')).toBeTruthy();
    expect(document.querySelector('input')).toBeNull(); // nothing leaks into the light DOM
  });

  it('renders a launcher button in launcher mode', () => {
    const el = document.createElement('au-ai-assistant');
    el.setAttribute('mode', 'launcher');
    document.body.append(el);
    expect(el.shadowRoot!.querySelector('button.launcher')?.getAttribute('aria-haspopup')).toBe('dialog');
  });

  it('opens a modal drawer, streams an answer, and emits DOM events without user text', async () => {
    mockFetch();
    const el = document.createElement('au-ai-assistant');
    el.setAttribute('api-base', 'http://api.test');
    document.body.append(el);
    const root = el.shadowRoot!;
    const events: { type: string; detail: unknown; composed: boolean; bubbles: boolean }[] = [];
    for (const type of ['au_ai_citation_clicked', 'au_ai_escalated', 'au_ai_language_switched'])
      document.addEventListener(type, (e) => events.push({ type, detail: (e as CustomEvent).detail, composed: e.composed, bubbles: e.bubbles }));
    root.addEventListener('click', (e) => (e.target as Element).closest?.('a') && e.preventDefault(), true);

    const input = root.querySelector<HTMLInputElement>('form[role="search"] input')!;
    input.value = SECRET;
    root.querySelector<HTMLFormElement>('form[role="search"]')!.requestSubmit();

    const dialog = await vi.waitFor(() => {
      const d = root.querySelector('[role="dialog"]');
      if (!d) throw new Error('no dialog');
      return d as HTMLElement;
    });
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(root.querySelector('[aria-live="polite"]')).toBeTruthy();

    const card = await vi.waitFor(() => {
      const c = root.querySelector<HTMLAnchorElement>('.cites a.card');
      if (!c || !root.querySelector('.fb')) throw new Error('not done');
      return c;
    });
    expect(root.querySelector('.md table th[scope="col"]')?.textContent).toBe('Tenure');
    expect(root.querySelector('[role="alert"]')?.textContent).toContain('do not share');

    card.click();
    const hindi = root.querySelector<HTMLButtonElement>('.langs button:nth-child(2)')!;
    expect(hindi.textContent).toBe('\u0939\u093f\u0902\u0926\u0940'); // हिंदी (guards against mojibake in sources)
    expect(root.querySelector('button[aria-label="Close assistant"]')!.textContent).toBe('\u00d7');
    hindi.click();
    root.querySelector<HTMLAnchorElement>('a.escalate')!.click();

    expect(events.map((e) => e.type)).toEqual(['au_ai_citation_clicked', 'au_ai_language_switched', 'au_ai_escalated']);
    expect(events.every((e) => e.bubbles && e.composed)).toBe(true);
    expect(events[0].detail).toEqual({ turn_id: 'turn-1', index: 1, url: 'https://www.au.bank.in/rates' });
    expect(events[1].detail).toEqual({ from: 'auto', to: 'hi-Deva' });
    expect(events[2].detail).toEqual({ turn_id: 'turn-1', route: 'SINGLE_INFO' });
    const serialized = JSON.stringify(events);
    for (const word of SECRET.split(' ')) if (word.length > 3) expect(serialized).not.toContain(word);

    dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await vi.waitFor(() => {
      if (root.querySelector('[role="dialog"]')) throw new Error('still open');
    });
    expect(root.activeElement).toBe(input);
  });

  it('does not open or steal focus when clicking the bar input, and localizes trigger UI by lang', () => {
    const el = document.createElement('au-ai-assistant');
    el.setAttribute('lang', 'hi-Latn');
    document.body.append(el);
    const root = el.shadowRoot!;
    const input = root.querySelector<HTMLInputElement>('form[role="search"] input')!;
    const submit = root.querySelector<HTMLButtonElement>('form[role="search"] button[type="submit"]')!;
    expect(submit.textContent).toBe('Poochhein');
    expect(root.querySelector('.au-trigger')?.getAttribute('lang')).toBe('hi-Latn');

    input.focus();
    input.click();
    input.value = 'home loan';
    expect(root.querySelector('[role="dialog"]')).toBeNull();
    expect(root.activeElement).toBe(input);

    el.setAttribute('lang', 'hi-Deva');
    const updatedInput = root.querySelector<HTMLInputElement>('form[role="search"] input')!;
    const updatedSubmit = root.querySelector<HTMLButtonElement>('form[role="search"] button[type="submit"]')!;
    expect(updatedInput.value).toBe('home loan');
    expect(updatedSubmit.textContent).toBe('\u092a\u0942\u091b\u0947\u0902');
    expect(root.querySelector('.au-trigger')?.getAttribute('lang')).toBe('hi');

    el.setAttribute('mode', 'launcher');
    expect(root.querySelector('button.launcher')?.textContent).toContain('AURA');
  });

  it('marks host siblings aria-hidden while open and emits au_ai_escalated on support chips', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/v1/widget-config'))
          return Response.json({ config_version: 1, starter_chips: [], ai_generation_enabled: true, support_links: [] });
        if (url.endsWith('/v1/query'))
          return new Response(
            sse([
              ['meta', { turn_id: 'turn-s', route: 'SECURE_ESCALATION', detected_language: 'en', cache_hit: false, pii_warning: null, ai_generation_enabled: true }],
              ['token', { text: 'Please contact support.' }],
              ['chips', { kind: 'support', chips: [{ id: 'sup-1', label: 'Visit Support', url: 'https://www.au.bank.in/support' }] }],
              ['done', { turn_id: 'turn-s', latency_ms: 5, refusal: false, grounded: true }],
            ]),
          );
        return Response.json({ ok: true });
      }),
    );

    const sibling = document.createElement('main');
    const el = document.createElement('au-ai-assistant');
    el.setAttribute('api-base', 'http://api.test');
    document.body.append(sibling, el);

    const root = el.shadowRoot!;
    root.addEventListener('click', (e) => (e.target as Element).closest?.('a') && e.preventDefault(), true);

    const escalated: unknown[] = [];
    document.addEventListener('au_ai_escalated', (e) => escalated.push((e as CustomEvent).detail));

    const input = root.querySelector<HTMLInputElement>('form[role="search"] input')!;
    input.value = 'Lost card';
    root.querySelector<HTMLFormElement>('form[role="search"]')!.requestSubmit();

    const supChip = await vi.waitFor(() => {
      const a = root.querySelector<HTMLAnchorElement>('.chips a.chip');
      if (!a) throw new Error('no support chip');
      return a;
    });
    expect(sibling.getAttribute('aria-hidden')).toBe('true');

    supChip.click();
    expect(escalated).toEqual([{ turn_id: 'turn-s', route: 'SECURE_ESCALATION' }]);

    root.querySelector<HTMLButtonElement>('button[aria-label="Close assistant"]')!.click();
    await vi.waitFor(() => expect(sibling.getAttribute('aria-hidden')).toBeNull());
  });

  it('emit() strips anything that is not structural metadata', () => {
    const target = new EventTarget();
    let detail: unknown;
    target.addEventListener('au_ai_escalated', (e) => (detail = (e as CustomEvent).detail));
    emit(target, 'au_ai_escalated', { turn_id: SECRET, route: 'SECURE_ESCALATION', extra: SECRET } as never);
    expect(detail).toEqual({ turn_id: null, route: 'SECURE_ESCALATION' });
  });
});
