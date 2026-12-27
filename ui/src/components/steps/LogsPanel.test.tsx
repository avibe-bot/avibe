/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { LogEntry } from '../../context/ApiContext';
import type { TFunction } from 'i18next';
import { createSystemApi } from '../../lib/apiClient/domains/systemApi';
import { createApiTransport } from '../../lib/apiClient/transport';
import { LogsPanel } from './LogsPanel';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

const api = vi.hoisted(() => ({
  getLogs: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts ? `${key}:${JSON.stringify(opts)}` : key,
  }),
}));

const makeLogs = (count: number): LogEntry[] =>
  Array.from({ length: count }, (_, idx) => ({
    timestamp: `2026-12-10 10:00:${String(idx % 60).padStart(2, '0')}`,
    level: idx % 10 === 0 ? 'ERROR' : 'INFO',
    logger: 'vibe.worker',
    source: 'service',
    message: `[worker.py:${idx}] - entry-${idx}`,
  }));

beforeEach(() => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  api.getLogs.mockResolvedValue({
    logs: makeLogs(450),
    total: 450,
    source: 'all',
    sources: [{ key: 'all', total: 450, path: '/tmp/vibe.log' }],
  });
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.clearAllMocks();
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
});

describe('LogsPanel windowing and visibility-aware refresh', () => {
  it('renders an initial 200-row slice, expands on Load more, and filters accurately', async () => {
    render(<LogsPanel />);

    // Newest entry (449) is rendered; entry 200 (the 250th newest) is beyond the initial 200 slice.
    expect(await screen.findByText('entry-449')).toBeTruthy();
    expect(screen.getByText('entry-250')).toBeTruthy();
    expect(screen.queryByText('entry-249')).toBeNull();
    expect(screen.getByText(/logs\.entriesCount:\{"filtered":450,"total":450\}/)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'projects.loadMore' }));
    expect(screen.getByText('entry-249')).toBeTruthy();
    expect(screen.getByText('entry-50')).toBeTruthy();
    expect(screen.queryByText('entry-49')).toBeNull();

    // Searching finds an entry that was outside the initial slice.
    const search = screen.getByPlaceholderText('logs.searchPlaceholder');
    fireEvent.change(search, { target: { value: 'entry-12' } });
    await waitFor(() => expect(screen.getByText('entry-12')).toBeTruthy());
    expect(screen.queryByText('entry-449')).toBeNull();
  });

  it('pauses 5s auto-refresh while the document is hidden and resumes on return', async () => {
    vi.useFakeTimers();
    api.getLogs.mockResolvedValue({
      logs: makeLogs(5),
      total: 5,
      source: 'all',
      sources: [],
    });

    render(<LogsPanel />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(api.getLogs).toHaveBeenCalledTimes(1);

    // Enable auto-refresh while visible — should not double-fetch immediately.
    fireEvent.click(screen.getByRole('button', { name: 'logs.autoRefresh' }));
    expect(api.getLogs).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(api.getLogs).toHaveBeenCalledTimes(2);

    // Hide tab — no fetches should fire during hidden intervals.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(api.getLogs).toHaveBeenCalledTimes(2);

    // Return to visible — refreshes immediately and resumes 5s cadence.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(api.getLogs).toHaveBeenCalledTimes(3);
  });

  it('shows loadErrorInitial on a real-transport 400 with no toast or 0 counts, keeps logs on 400 refresh, and drops them on 403 refusal', async () => {
    vi.useRealTimers();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const showToast = vi.fn();
    const realSystem = createSystemApi({
      transport: createApiTransport({ showToast, tRef: { current: ((k: string) => k) as TFunction } }),
      readAuthSession: async () => null,
    });
    api.getLogs.mockImplementation((lines?: number, source?: string) => realSystem.getLogs(lines, source));
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

    apiFetch
      .mockResolvedValueOnce(json({ ok: false, error: 'bad request' }, 400))
      .mockResolvedValueOnce(
        json({
          logs: [{ timestamp: '2026-12-27 10:00:00', level: 'INFO', logger: 'core', message: 'booted cleanly' }],
          total: 1,
          source: 'all',
          sources: [{ key: 'all', filename: 'all', path: '', exists: true, total: 1 }],
        }),
      )
      .mockResolvedValueOnce(json({ ok: false, error: 'bad request' }, 400))
      .mockResolvedValueOnce(json({ ok: false, error: 'forbidden' }, 403));

    render(<LogsPanel />);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('waits.loadErrorInitial');
    expect(screen.queryByText('logs.noLogsAvailable')).toBeNull();
    expect(screen.queryByText('logs.entriesCount')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('booted cleanly')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'common.refresh' }));
    expect((await screen.findByRole('alert')).textContent).toContain('waits.loadError');
    expect(screen.getByText('booted cleanly')).toBeTruthy();
    expect(showToast).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'common.refresh' }));
    expect((await screen.findByRole('alert')).textContent).toContain('waits.loadErrorInitial');
    expect(screen.queryByText('booted cleanly')).toBeNull();
    vi.restoreAllMocks();
  });

  it('skips overlapping auto-refresh polls while a slow read is still in flight', async () => {
    let resolveSlow!: (v: unknown) => void;
    api.getLogs
      .mockResolvedValueOnce({
        logs: makeLogs(1),
        total: 1,
        source: 'all',
        sources: [{ key: 'all', filename: 'all', path: '', exists: true, total: 1 }],
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveSlow = resolve;
          }),
      );

    render(<LogsPanel />);
    await waitFor(() => expect(api.getLogs).toHaveBeenCalledTimes(1));

    vi.useFakeTimers();
    fireEvent.click(screen.getByRole('button', { name: 'logs.autoRefresh' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(api.getLogs).toHaveBeenCalledTimes(2);

    // Next 5s tick arrives while the 2nd read is still pending: must skip instead of superseding it.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(api.getLogs).toHaveBeenCalledTimes(2);

    await act(async () => {
      resolveSlow({
        logs: [{ timestamp: '2026-12-27 10:05:00', level: 'INFO', logger: 'core', message: 'slow-reply-landed' }],
        total: 1,
        source: 'all',
        sources: [{ key: 'all', filename: 'all', path: '', exists: true, total: 1 }],
      });
      await Promise.resolve();
    });
    expect(screen.getByText('slow-reply-landed')).toBeTruthy();
  });
});
