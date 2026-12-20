import { render } from 'preact';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CitationCards } from '../src/components/CitationCards';
import { DisclaimerBanner } from '../src/components/DisclaimerBanner';
import { Message, type Msg } from '../src/components/Message';
import { Chips, StarterChips } from '../src/components/StarterChips';
import { strings } from '../src/i18n';

const t = strings('en');

function mount(vnode: preact.JSX.Element) {
  const el = document.createElement('div');
  document.body.append(el);
  render(vnode, el);
  return el;
}

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe('DisclaimerBanner', () => {
  it('renders custom or default AI notice and toggles keyword-only kill-switch status', () => {
    const el = mount(<DisclaimerBanner aiEnabled={true} t={t} />);
    expect(el.querySelector('[role="note"]')?.textContent).toContain(t.aiDefault);
    expect(el.querySelector('[role="status"]')).toBeNull();

    render(<DisclaimerBanner text="Custom disclaimer" aiEnabled={false} t={t} />, el);
    expect(el.querySelector('[role="note"]')?.textContent).toContain('Custom disclaimer');
    expect(el.querySelector('[role="status"]')?.textContent).toBe(t.keywordOnly);
  });
});

describe('CitationCards', () => {
  it('filters unsafe URLs, formats metadata, and calls onOpen', () => {
    const onOpen = vi.fn();
    const empty = mount(
      <CitationCards
        items={[{ index: 1, chunk_id: 'c0', url: 'javascript:alert(1)', title: 'Bad' }]}
        onOpen={onOpen}
        t={t}
      />,
    );
    expect(empty.querySelector('section.cites')).toBeNull();

    const el = mount(
      <CitationCards
        items={[
          {
            index: 1,
            chunk_id: 'c1',
            url: 'https://www.au.bank.in/savings',
            title: 'Savings Account',
            heading_path: ['Accounts', 'Savings'],
            effective_date: '2026-01-01',
          },
          { index: 2, chunk_id: 'c2', url: 'http://insecure.example/x', title: 'Blocked' },
        ]}
        onOpen={onOpen}
        t={t}
      />,
    );
    const links = el.querySelectorAll<HTMLAnchorElement>('a.card');
    expect(links).toHaveLength(1);
    expect(links[0].getAttribute('target')).toBe('_blank');
    expect(links[0].getAttribute('rel')).toContain('noopener');
    expect(el.querySelector('.meta')?.textContent).toBe('Accounts › Savings · 2026-01-01');
    links[0].addEventListener('click', (e) => e.preventDefault());
    links[0].click();
    expect(onOpen).toHaveBeenCalledOnce();
    expect(onOpen.mock.calls[0][0].chunk_id).toBe('c1');
  });
});

describe('StarterChips & Chips', () => {
  it('renders starter chips and sends query on click', () => {
    const onQuery = vi.fn();
    const empty = mount(<StarterChips chips={[]} onQuery={onQuery} t={t} />);
    expect(empty.querySelector('.starters')).toBeNull();

    const el = mount(
      <StarterChips chips={[{ label: 'FD rates', query: 'fixed deposit rates' }]} onQuery={onQuery} t={t} />,
    );
    expect(el.querySelector('.muted')?.textContent).toBe(t.tryAsking);
    el.querySelector<HTMLButtonElement>('button.chip')!.click();
    expect(onQuery).toHaveBeenCalledWith('fixed deposit rates');
  });

  it('wires support chips to onEscalate and blocks unsafe URLs', () => {
    const onQuery = vi.fn();
    const onEscalate = vi.fn();
    const el = mount(
      <Chips
        group={{
          kind: 'support',
          chips: [
            { id: 's1', label: 'Call Support', url: 'https://www.au.bank.in/contact-us' },
            { id: 's2', label: 'Unsafe', url: 'javascript:alert(1)' },
          ],
        }}
        onQuery={onQuery}
        onEscalate={onEscalate}
        t={t}
      />,
    );
    const links = el.querySelectorAll<HTMLAnchorElement>('a.chip');
    expect(links).toHaveLength(1);
    links[0].addEventListener('click', (e) => e.preventDefault());
    links[0].click();
    expect(onEscalate).toHaveBeenCalledOnce();
    expect(onQuery).not.toHaveBeenCalled();
  });
});

describe('Message', () => {
  it('renders user messages, assistant alerts, escalation CTA, and accessible feedback', async () => {
    const fetchMock = vi.fn(async () => Response.json({ ok: true }));
    vi.stubGlobal('fetch', fetchMock);
    const onQuery = vi.fn();
    const onCite = vi.fn();
    const onEscalate = vi.fn();

    const userMsg: Msg = { id: 'u1', role: 'user', text: 'What is FD rate?', citations: [], chips: [] };
    const uEl = mount(
      <Message
        m={userMsg}
        t={t}
        apiBase="http://api.test"
        supportUrl="https://www.au.bank.in/contact"
        onQuery={onQuery}
        onCite={onCite}
        onEscalate={onEscalate}
      />,
    );
    expect(uEl.querySelector('.msg.user .sr-only')?.textContent).toContain(t.you);

    const botMsg: Msg = {
      id: 'b1',
      role: 'assistant',
      text: 'Rates start at **7%**.',
      turnId: 'turn-42',
      meta: {
        turn_id: 'turn-42',
        route: 'SECURE_ESCALATION',
        detected_language: 'hi-Latn',
        cache_hit: false,
        pii_warning: 'Never share OTP.',
        ai_generation_enabled: true,
      },
      citations: [],
      chips: [{ kind: 'support', chips: [{ id: 'c1', label: 'Contact', url: 'https://www.au.bank.in/support' }] }],
      done: true,
    };
    const bEl = mount(
      <Message
        m={botMsg}
        t={t}
        apiBase="http://api.test"
        supportUrl="https://www.au.bank.in/contact"
        onQuery={onQuery}
        onCite={onCite}
        onEscalate={onEscalate}
      />,
    );
    expect(bEl.querySelector('.msg.bot')?.getAttribute('lang')).toBe('hi-Latn');
    expect(bEl.querySelector('[role="alert"]')?.textContent).toBe('Never share OTP.');

    const supportChip = bEl.querySelector<HTMLAnchorElement>('.chips a.chip')!;
    supportChip.addEventListener('click', (e) => e.preventDefault());
    supportChip.click();
    expect(onEscalate).toHaveBeenCalledTimes(1);

    const cta = bEl.querySelector<HTMLAnchorElement>('a.btn.primary')!;
    cta.addEventListener('click', (e) => e.preventDefault());
    cta.click();
    expect(onEscalate).toHaveBeenCalledTimes(2);

    const up = bEl.querySelector<HTMLButtonElement>(`button[aria-label="${t.helpful}"]`)!;
    const down = bEl.querySelector<HTMLButtonElement>(`button[aria-label="${t.notHelpful}"]`)!;
    expect(up.querySelector('[aria-hidden="true"]')?.textContent).toBe('👍');
    expect(down.querySelector('[aria-hidden="true"]')?.textContent).toBe('👎');

    up.click();
    await vi.waitFor(() => {
      const status = bEl.querySelector('.fb [role="status"]');
      expect(status?.textContent).toBe(t.thanks);
      expect(status?.getAttribute('aria-live')).toBe('polite');
    });
    expect(up.getAttribute('aria-pressed')).toBe('true');
    expect(up.disabled).toBe(true);
    expect(down.disabled).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith(
      'http://api.test/v1/feedback',
      expect.objectContaining({
        method: 'POST',
        credentials: 'omit',
        body: JSON.stringify({ turn_id: 'turn-42', helpful: true }),
      }),
    );
  });

  it('resets feedback state when feedback request fails', async () => {
    let resolveFetch!: (r: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise<Response>((res) => {
        resolveFetch = res;
      })),
    );
    const botMsg: Msg = {
      id: 'b2',
      role: 'assistant',
      text: 'Answer',
      turnId: 'turn-99',
      citations: [],
      chips: [],
      done: true,
    };
    const el = mount(
      <Message
        m={botMsg}
        t={t}
        apiBase="http://api.test"
        supportUrl="https://www.au.bank.in/"
        onQuery={vi.fn()}
        onCite={vi.fn()}
        onEscalate={vi.fn()}
      />,
    );
    const up = el.querySelector<HTMLButtonElement>(`button[aria-label="${t.helpful}"]`)!;
    up.click();
    await vi.waitFor(() => expect(up.disabled).toBe(true));
    resolveFetch(new Response('fail', { status: 500 }));
    await vi.waitFor(() => {
      expect(up.getAttribute('aria-pressed')).toBe('false');
      expect(up.disabled).toBe(false);
    });
    expect(el.querySelector('.fb [role="status"]')).toBeNull();
  });
});
