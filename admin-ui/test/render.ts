import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, vi } from 'vitest';
import type { Api } from '../src/api';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: Array<{ root: Root; container: HTMLElement }> = [];

afterEach(() => {
  while (mounted.length) {
    const item = mounted.pop()!;
    act(() => {
      item.root.unmount();
    });
    item.container.remove();
  }
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

export function render(node: ReactNode) {
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(node);
  });
  const handle = {
    container,
    rerender: (next: ReactNode) => {
      act(() => {
        root.render(next);
      });
    },
    unmount: () => {
      act(() => {
        root.unmount();
      });
      container.remove();
    },
  };
  mounted.push({ root, container });
  return handle;
}

export async function flushPromises() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

export async function click(el: Element) {
  await act(async () => {
    (el as HTMLElement).click();
  });
}

export async function changeValue(el: HTMLInputElement | HTMLSelectElement, value: string) {
  await act(async () => {
    const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    setter?.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

export async function submitForm(form: HTMLFormElement) {
  await act(async () => {
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
}

export function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

export function makeMockApi(overrides: Partial<Api> = {}): Api {
  return {
    crawlStatus: vi.fn(async () => ({ active_index_version: 1, crawl_in_progress: false, versions: [], runs: [] })),
    triggerCrawl: vi.fn(async () => ({ status: 'started' })),
    reindexUrl: vi.fn(async (url: string) => ({
      status: 'indexed',
      url,
      doc_id: 'doc-1',
      chunks: 4,
      elapsed_ms: 120,
      cache_invalidated: 2,
    })),
    rollback: vi.fn(async () => ({ active_index_version: 2, previous: 1 })),
    getKillSwitch: vi.fn(async () => ({ ai_generation_enabled: true })),
    setKillSwitch: vi.fn(async (ai_generation_enabled: boolean) => ({ ai_generation_enabled })),
    contentGaps: vi.fn(async () => ({ items: [] })),
    conflicts: vi.fn(async () => ({ items: [] })),
    resolveConflict: vi.fn(async () => ({ ok: true })),
    ...overrides,
  };
}
