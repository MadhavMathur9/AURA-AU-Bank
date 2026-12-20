import { describe, expect, it, vi } from 'vitest';
import { App } from '../src/App';
import { Login } from '../src/Login';
import { changeValue, click, flushPromises, render, submitForm } from './render';

describe('Login', () => {
  it('shows expired notice and disables submit when token is empty', () => {
    const { container } = render(<Login expired={true} onLogin={vi.fn()} />);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('session expired');
    const btn = container.querySelector('button[type="submit"]') as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
  });

  it('validates token against kill-switch endpoint and invokes onLogin on success', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ai_generation_enabled: true })));
    const onLogin = vi.fn();
    const { container } = render(<Login expired={false} onLogin={onLogin} />);

    const input = container.querySelector('#token') as HTMLInputElement;
    await changeValue(input, '  secret-jwt  ');
    const form = container.querySelector('form') as HTMLFormElement;
    await submitForm(form);
    await flushPromises();

    expect(onLogin).toHaveBeenCalledTimes(1);
    expect(onLogin.mock.calls[0][1]).toBe('secret-jwt');
  });

  it('shows 401 rejection and network error messages', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })));
    const { container } = render(<Login expired={false} onLogin={vi.fn()} />);
    const input = container.querySelector('#token') as HTMLInputElement;
    const form = container.querySelector('form') as HTMLFormElement;

    await changeValue(input, 'bad-tok');
    await submitForm(form);
    await flushPromises();
    expect(container.querySelector('[role="alert"]')?.textContent).toBe('Token rejected (401).');

    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new Error('ECONNREFUSED');
    }));
    await submitForm(form);
    await flushPromises();
    expect(container.querySelector('[role="alert"]')?.textContent).toBe('Could not reach API: ECONNREFUSED');
  });
});

describe('App', () => {
  it('transitions from Login to shell, switches across all 6 panels, signs out, and handles 401 expiry', async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith('/v1/admin/kill-switch')) return Response.json({ ai_generation_enabled: true });
      if (url.endsWith('/v1/admin/crawl/status')) {
        return Response.json({ active_index_version: 3, crawl_in_progress: false, versions: [], runs: [] });
      }
      if (url.includes('/v1/admin/conflicts')) return Response.json({ items: [] });
      if (url.includes('/v1/admin/content-gaps')) return Response.json({ items: [] });
      return Response.json({});
    });
    vi.stubGlobal('fetch', fetchMock);

    const { container } = render(<App />);
    expect(container.querySelector('h1')?.textContent).toBe('AURA Admin');

    // Sign in
    await changeValue(container.querySelector('#token') as HTMLInputElement, 'admin-tok');
    await submitForm(container.querySelector('form') as HTMLFormElement);
    await flushPromises();

    // Default panel is Crawl monitor
    expect(container.querySelector('main h2')?.textContent).toBe('Crawl monitor');
    expect(container.querySelector('nav button[aria-current="page"]')?.textContent).toBe('Crawl monitor');

    // Switch through all remaining panels
    const panelHeadings: Array<[string, string]> = [
      ['Index versions', 'Index versions'],
      ['Re-index URL', 'Re-index a single URL'],
      ['Kill-switch', 'AI generation kill-switch'],
      ['Conflict queue', 'Conflict queue'],
      ['Content gaps', 'Content gaps'],
    ];

    for (const [label, expectedH2] of panelHeadings) {
      const navBtn = Array.from(container.querySelectorAll('nav button')).find((b) => b.textContent === label)!;
      await click(navBtn);
      await flushPromises();
      expect(container.querySelector('main h2')?.textContent).toBe(expectedH2);
      expect(navBtn.getAttribute('aria-current')).toBe('page');
    }

    // 401 on any panel call returns to Login with expired notice
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })));
    const refreshBtn = Array.from(container.querySelectorAll('main button')).find((b) => b.textContent === 'Refresh')!;
    await click(refreshBtn);
    await flushPromises();
    expect(container.querySelector('main.login')).not.toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('session expired');

    // Sign back in and sign out manually
    vi.stubGlobal('fetch', fetchMock);
    await changeValue(container.querySelector('#token') as HTMLInputElement, 'admin-tok');
    await submitForm(container.querySelector('form') as HTMLFormElement);
    await flushPromises();

    const signOutBtn = Array.from(container.querySelectorAll('header button')).find((b) => b.textContent === 'Sign out')!;
    await click(signOutBtn);
    expect(container.querySelector('main.login')).not.toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });
});
