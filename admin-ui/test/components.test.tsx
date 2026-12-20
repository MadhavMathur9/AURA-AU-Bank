import { describe, expect, it, vi } from 'vitest';
import { UnauthorizedError } from '../src/api';
import { autoColumns, DataTable, fmt } from '../src/components/DataTable';
import { Notice } from '../src/components/Notice';
import { errorText, useLoad } from '../src/hooks';
import { deferred, flushPromises, render } from './render';

describe('Notice', () => {
  it('omits empty status and alert elements when info and error are null or empty', () => {
    const { container, rerender } = render(<Notice />);
    expect(container.querySelector('[role="status"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();

    rerender(<Notice error="" info="" />);
    expect(container.querySelector('[role="status"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();

    rerender(<Notice error={null} info="   " />);
    expect(container.querySelector('[role="status"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('renders alert for error and status for non-empty info', () => {
    const { container } = render(<Notice error="Something failed" info="Saved successfully" />);
    const alert = container.querySelector('[role="alert"]');
    const status = container.querySelector('[role="status"]');
    expect(alert?.textContent).toBe('Something failed');
    expect(status?.textContent).toBe('Saved successfully');
  });
});

describe('DataTable', () => {
  it('renders empty state when rows is empty', () => {
    const { container } = render(<DataTable caption="Empty list" columns={[{ key: 'id', label: 'ID' }]} rows={[]} empty="Nothing here." />);
    expect(container.querySelector('table')).toBeNull();
    expect(container.querySelector('p.muted')?.textContent).toBe('Nothing here.');
  });

  it('formats values, renders custom cells, and builds autoColumns', () => {
    const rows = [
      {
        run_id: 'r1',
        ok: true,
        score: 0.12345,
        count: 7,
        empty: null,
        created_at: '2026-12-18T10:00:00Z',
        meta: { a: 1 },
        error_log: 'hidden',
      },
    ];
    const cols = autoColumns(rows, ['error_log']);
    expect(cols.map((c) => c.key)).toEqual(['run_id', 'ok', 'score', 'count', 'empty', 'created_at', 'meta']);
    expect(cols.find((c) => c.key === 'run_id')?.label).toBe('run id');
    expect(autoColumns([])).toEqual([]);

    const { container } = render(
      <DataTable
        caption="Runs"
        rows={rows}
        columns={[
          ...cols,
          { key: 'custom', label: 'Custom', render: (r) => <span data-custom>{String(r.run_id)}!</span> },
        ]}
      />,
    );

    const region = container.querySelector('[role="region"]');
    expect(region?.getAttribute('aria-label')).toBe('Runs');
    expect(container.querySelector('caption')?.textContent).toBe('Runs');
    const cells = Array.from(container.querySelectorAll('tbody td')).map((td) => td.textContent);
    expect(cells[0]).toBe('r1');
    expect(cells[1]).toBe('Yes');
    expect(cells[2]).toBe('0.123');
    expect(cells[3]).toBe('7');
    expect(cells[4]).toBe('—');
    expect(cells[6]).toBe('{"a":1}');
    expect(cells[7]).toBe('r1!');
    expect(fmt(false)).toBe('No');
  });
});

describe('useLoad', () => {
  function Probe({ filter, fetcher }: { filter: string; fetcher: (filter: string, signal: AbortSignal) => Promise<string> }) {
    const { data, error, loading, reload } = useLoad((signal) => fetcher(filter, signal), [filter, fetcher]);
    return (
      <div>
        <span data-loading>{String(loading)}</span>
        <span data-data>{data ?? 'null'}</span>
        <span data-error>{error ?? 'null'}</span>
        <button type="button" onClick={reload}>
          Reload
        </button>
      </div>
    );
  }

  it('aborts stale requests and prevents older responses from overwriting newer ones', async () => {
    const first = deferred<string>();
    const second = deferred<string>();
    const signals: AbortSignal[] = [];

    const fetcher = vi.fn((filter: string, signal: AbortSignal) => {
      signals.push(signal);
      return filter === 'first' ? first.promise : second.promise;
    });

    const { container, rerender } = render(<Probe filter="first" fetcher={fetcher} />);
    expect(signals).toHaveLength(1);
    expect(signals[0].aborted).toBe(false);
    expect(container.querySelector('[data-loading]')?.textContent).toBe('true');

    // Rapid filter switch before first resolves
    rerender(<Probe filter="second" fetcher={fetcher} />);
    expect(signals[0].aborted).toBe(true);
    expect(signals).toHaveLength(2);
    expect(signals[1].aborted).toBe(false);

    // Newer request resolves first
    second.resolve('newer-data');
    await flushPromises();
    expect(container.querySelector('[data-data]')?.textContent).toBe('newer-data');
    expect(container.querySelector('[data-loading]')?.textContent).toBe('false');

    // Stale first request resolves later — must NOT overwrite newer-data
    first.resolve('stale-data');
    await flushPromises();
    expect(container.querySelector('[data-data]')?.textContent).toBe('newer-data');
    expect(container.querySelector('[data-error]')?.textContent).toBe('null');
  });

  it('ignores stale rejections, AbortError, and UnauthorizedError, while surfacing real errors', async () => {
    const d1 = deferred<string>();
    const d2 = deferred<string>();
    const fetcher = vi.fn((filter: string) => (filter === 'one' ? d1.promise : d2.promise));

    const { container, rerender } = render(<Probe filter="one" fetcher={fetcher} />);
    rerender(<Probe filter="two" fetcher={fetcher} />);

    // Stale request rejects after switch -> ignored
    d1.reject(new Error('stale failure'));
    await flushPromises();
    expect(container.querySelector('[data-error]')?.textContent).toBe('null');
    expect(container.querySelector('[data-loading]')?.textContent).toBe('true');

    // Active request rejects with real error -> surfaced
    d2.reject(new Error('network down'));
    await flushPromises();
    expect(container.querySelector('[data-error]')?.textContent).toBe('network down');
    expect(container.querySelector('[data-loading]')?.textContent).toBe('false');

    // UnauthorizedError and AbortError -> error remains null on fresh probe
    const unauthFetcher = vi.fn(async () => {
      throw new UnauthorizedError();
    });
    const unauthView = render(<Probe filter="unauth" fetcher={unauthFetcher} />);
    await flushPromises();
    expect(unauthView.container.querySelector('[data-error]')?.textContent).toBe('null');

    const abortFetcher = vi.fn(async () => {
      throw new DOMException('Aborted', 'AbortError');
    });
    const abortView = render(<Probe filter="abort" fetcher={abortFetcher} />);
    await flushPromises();
    expect(abortView.container.querySelector('[data-error]')?.textContent).toBe('null');
    expect(errorText('plain')).toBe('plain');
  });

  it('aborts in-flight request on unmount', () => {
    const signals: AbortSignal[] = [];
    const pending = deferred<string>();
    const fetcher = vi.fn((_f: string, signal: AbortSignal) => {
      signals.push(signal);
      return pending.promise;
    });

    const { unmount } = render(<Probe filter="x" fetcher={fetcher} />);
    expect(signals[0].aborted).toBe(false);
    unmount();
    expect(signals[0].aborted).toBe(true);
  });
});
