import { act } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { Conflicts } from '../src/panels/Conflicts';
import { ContentGaps } from '../src/panels/ContentGaps';
import { CrawlMonitor } from '../src/panels/CrawlMonitor';
import { IndexVersions } from '../src/panels/IndexVersions';
import { KillSwitch } from '../src/panels/KillSwitch';
import { ReindexUrl } from '../src/panels/ReindexUrl';
import { changeValue, click, deferred, flushPromises, makeMockApi, render, submitForm } from './render';

describe('CrawlMonitor', () => {
  it('renders crawl status, triggers crawl with maxPages, and auto-refreshes while running', async () => {
    vi.useFakeTimers();
    const crawlStatus = vi
      .fn()
      .mockResolvedValueOnce({
        active_index_version: 5,
        crawl_in_progress: true,
        versions: [],
        runs: [{ run_id: 'run-1', status: 'running', error_log: 'secret-trace' }],
      })
      .mockResolvedValue({
        active_index_version: 5,
        crawl_in_progress: false,
        versions: [],
        runs: [{ run_id: 'run-1', status: 'completed', error_log: 'secret-trace' }],
      });
    const api = makeMockApi({ crawlStatus });

    const { container } = render(<CrawlMonitor api={api} />);
    await flushPromises();

    expect(container.textContent).toContain('Yes (auto-refreshing)');
    expect(container.textContent).not.toContain('secret-trace');
    const triggerBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Trigger full crawl') as HTMLButtonElement;
    expect(triggerBtn.disabled).toBe(true);

    // 10s interval triggers reload
    await act(async () => {
      vi.advanceTimersByTime(10_000);
    });
    await flushPromises();
    expect(crawlStatus).toHaveBeenCalledTimes(2);
    expect(triggerBtn.disabled).toBe(false);

    // Trigger with maxPages
    await changeValue(container.querySelector('#max-pages') as HTMLInputElement, '25');
    await submitForm(container.querySelector('form') as HTMLFormElement);
    await flushPromises();
    expect(api.triggerCrawl).toHaveBeenCalledWith(25);
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Full crawl started.');
  });

  it('surfaces trigger errors in alert notice', async () => {
    const api = makeMockApi({
      triggerCrawl: vi.fn(async () => {
        throw new Error('a crawl is already running');
      }),
    });
    const { container } = render(<CrawlMonitor api={api} />);
    await flushPromises();

    await submitForm(container.querySelector('form') as HTMLFormElement);
    await flushPromises();
    expect(container.querySelector('[role="alert"]')?.textContent).toBe('a crawl is already running');
  });
});

describe('IndexVersions', () => {
  const sampleVersions = [
    { version_id: 3, status: 'active', documents: 120, chunks: 900, created_at: '2026-12-18T10:00:00Z', activated_at: '2026-12-18T10:05:00Z', notes: 'latest' },
    { version_id: 2, status: 'archived', documents: 110, chunks: 850, created_at: '2026-12-17T10:00:00Z', activated_at: null, notes: 'prev' },
  ];

  it('uses accessible inline two-step confirmation for rollback to previous version instead of window.confirm', async () => {
    const confirmSpy = vi.fn(() => true);
    vi.stubGlobal('confirm', confirmSpy);

    const api = makeMockApi({
      crawlStatus: vi.fn(async () => ({ active_index_version: 3, versions: sampleVersions, runs: [] })),
      rollback: vi.fn(async () => ({ active_index_version: 2, previous: 3 })),
    });
    const { container } = render(<IndexVersions api={api} />);
    await flushPromises();

    const rollbackBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Roll back to previous version')!;
    await click(rollbackBtn);

    expect(confirmSpy).not.toHaveBeenCalled();
    expect(api.rollback).not.toHaveBeenCalled();

    const group = container.querySelector('[role="group"][aria-label="Confirm roll back to previous version"]');
    expect(group).not.toBeNull();
    const cancelBtn = container.querySelector('button[aria-label="Cancel roll back to previous version"]')!;
    await click(cancelBtn);
    expect(container.querySelector('[role="group"]')).toBeNull();
    expect(api.rollback).not.toHaveBeenCalled();

    // Re-open and confirm
    await click(Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Roll back to previous version')!);
    const confirmBtn = container.querySelector('button[aria-label="Confirm roll back to previous version"]')!;
    await click(confirmBtn);
    await flushPromises();

    expect(api.rollback).toHaveBeenCalledWith(undefined);
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Active index is now v2 (was v3).');
  });

  it('uses accessible inline confirmation for activating a specific archived version', async () => {
    const confirmSpy = vi.fn(() => true);
    vi.stubGlobal('confirm', confirmSpy);

    const api = makeMockApi({
      crawlStatus: vi.fn(async () => ({ active_index_version: 3, versions: sampleVersions, runs: [] })),
      rollback: vi.fn(async () => ({ active_index_version: 2, previous: 3 })),
    });
    const { container } = render(<IndexVersions api={api} />);
    await flushPromises();

    const activateBtns = Array.from(container.querySelectorAll('tbody button'));
    expect(activateBtns.map((b) => b.textContent)).toEqual(['Activate v2']);

    await click(activateBtns[0]);
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(api.rollback).not.toHaveBeenCalled();

    const confirmBtn = container.querySelector('button[aria-label="Confirm activate version 2"]')!;
    const cancelBtn = container.querySelector('button[aria-label="Cancel activate version 2"]')!;
    expect(cancelBtn).not.toBeNull();

    await click(confirmBtn);
    await flushPromises();
    expect(api.rollback).toHaveBeenCalledWith(2);
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Active index is now v2 (was v3).');
  });
});

describe('ReindexUrl', () => {
  it('submits trimmed URL and displays stats on success and alert on error', async () => {
    const api = makeMockApi();
    const { container } = render(<ReindexUrl api={api} />);

    await changeValue(container.querySelector('#reindex-url') as HTMLInputElement, '  https://www.au.bank.in/savings  ');
    await submitForm(container.querySelector('form') as HTMLFormElement);
    await flushPromises();

    expect(api.reindexUrl).toHaveBeenCalledWith('https://www.au.bank.in/savings');
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Re-index indexed in 120 ms.');
    expect(container.querySelector('dl.stats')?.textContent).toContain('doc-1');

    const failApi = makeMockApi({
      reindexUrl: vi.fn(async () => {
        throw new Error('domain not allow-listed');
      }),
    });
    const failView = render(<ReindexUrl api={failApi} />);
    await changeValue(failView.container.querySelector('#reindex-url') as HTMLInputElement, 'https://evil.example/');
    await submitForm(failView.container.querySelector('form') as HTMLFormElement);
    await flushPromises();
    expect(failView.container.querySelector('[role="alert"]')?.textContent).toBe('domain not allow-listed');
  });
});

describe('KillSwitch', () => {
  it('requires inline two-step confirmation to disable AI generation without calling window.confirm', async () => {
    const confirmSpy = vi.fn(() => true);
    vi.stubGlobal('confirm', confirmSpy);

    const getKillSwitch = vi
      .fn()
      .mockResolvedValueOnce({ ai_generation_enabled: true })
      .mockResolvedValueOnce({ ai_generation_enabled: false });
    const api = makeMockApi({
      getKillSwitch,
      setKillSwitch: vi.fn(async (enabled) => ({ ai_generation_enabled: enabled })),
    });

    const { container } = render(<KillSwitch api={api} />);
    await flushPromises();
    expect(container.textContent).toContain('ENABLED');

    const disableBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Disable AI generation')!;
    await click(disableBtn);

    expect(confirmSpy).not.toHaveBeenCalled();
    expect(api.setKillSwitch).not.toHaveBeenCalled();

    const cancelBtn = container.querySelector('button[aria-label="Cancel disable AI generation"]')!;
    await click(cancelBtn);
    expect(api.setKillSwitch).not.toHaveBeenCalled();

    await click(Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Disable AI generation')!);
    const confirmBtn = container.querySelector('button[aria-label="Confirm disable AI generation"]')!;
    await click(confirmBtn);
    await flushPromises();

    expect(api.setKillSwitch).toHaveBeenCalledWith(false);
    expect(container.querySelector('[role="status"]')?.textContent).toBe('AI generation is now disabled.');
    expect(container.textContent).toContain('DISABLED — keyword search only');

    // Re-enabling works in one click
    const enableBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Enable AI generation')!;
    await click(enableBtn);
    await flushPromises();
    expect(api.setKillSwitch).toHaveBeenCalledWith(true);
  });
});

describe('Conflicts', () => {
  it('filters resolved alerts without stale race and resolves an open alert', async () => {
    const resolvedReq = deferred<{ items: Array<Record<string, unknown>> }>();
    const reopenReq = deferred<{ items: Array<Record<string, unknown>> }>();
    const conflicts = vi
      .fn()
      .mockResolvedValueOnce({
        items: [
          {
            alert_id: 'a-1',
            alert_type: 'rate_mismatch',
            product_line: 'savings',
            description: 'Rate differs',
            affected_urls: ['https://www.au.bank.in/a'],
            index_version: 2,
            created_at: '2026-12-18T10:00:00Z',
            resolved: false,
          },
        ],
      })
      .mockResolvedValueOnce({ items: [] })
      .mockImplementationOnce(() => resolvedReq.promise)
      .mockImplementationOnce(() => reopenReq.promise);

    const api = makeMockApi({ conflicts });
    const { container } = render(<Conflicts api={api} />);
    await flushPromises();

    expect(container.textContent).toContain('Rate differs');
    const resolveBtn = Array.from(container.querySelectorAll('tbody button')).find((b) => b.textContent === 'Resolve')!;
    await click(resolveBtn);
    await flushPromises();
    expect(api.resolveConflict).toHaveBeenCalledWith('a-1');
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Alert marked as resolved.');

    // Toggle checkbox rapidly to test stale response rejection on filter switch
    const checkbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement;
    await click(checkbox); // resolved=true -> resolvedReq
    await click(checkbox); // resolved=false -> reopenReq

    expect(conflicts).toHaveBeenCalledWith(true, expect.any(AbortSignal));
    expect(conflicts).toHaveBeenCalledWith(false, expect.any(AbortSignal));

    // Newer request resolves first with fresh open item
    reopenReq.resolve({
      items: [
        {
          alert_id: 'a-2',
          alert_type: 'fee_mismatch',
          product_line: 'cards',
          description: 'Fresh open conflict',
          affected_urls: [],
          index_version: 3,
          created_at: '2026-12-18T11:00:00Z',
          resolved: false,
        },
      ],
    });
    await flushPromises();
    expect(container.textContent).toContain('Fresh open conflict');

    // Stale resolved=true response arrives late and must NOT overwrite
    resolvedReq.resolve({
      items: [
        {
          alert_id: 'a-old',
          alert_type: 'stale',
          product_line: 'loans',
          description: 'Stale resolved conflict',
          affected_urls: [],
          index_version: 1,
          created_at: '2026-12-18T09:00:00Z',
          resolved: true,
        },
      ],
    });
    await flushPromises();
    expect(container.textContent).toContain('Fresh open conflict');
    expect(container.textContent).not.toContain('Stale resolved conflict');
  });
});

describe('ContentGaps', () => {
  it('loads gaps with default limit 100, updates on select change, and shows empty state', async () => {
    const contentGaps = vi
      .fn()
      .mockResolvedValueOnce({
        items: [
          {
            gap_id: 'g-1',
            created_at: '2026-12-18T10:00:00Z',
            redacted_query: 'What is locker fee?',
            detected_intent: 'fees',
            top_rerank_score: 0.21,
            trigger_reason: 'low_score',
          },
        ],
      })
      .mockResolvedValueOnce({ items: [] });

    const api = makeMockApi({ contentGaps });
    const { container } = render(<ContentGaps api={api} />);
    await flushPromises();

    expect(contentGaps).toHaveBeenCalledWith(100, expect.any(AbortSignal));
    expect(container.textContent).toContain('What is locker fee?');

    const select = container.querySelector('#gap-limit') as HTMLSelectElement;
    await changeValue(select, '250');
    await flushPromises();

    expect(contentGaps).toHaveBeenCalledWith(250, expect.any(AbortSignal));
    expect(container.textContent).toContain('No content gaps recorded.');
  });
});
