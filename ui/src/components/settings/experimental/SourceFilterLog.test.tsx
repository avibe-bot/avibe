/* @vitest-environment jsdom */

// Focused tests for bounded client-side line diff and SettingsSourceFilterLogPage:
// unchanged-run folding, huge-input non-freeze fallback, filter chips, cursor paging,
// failed reason cards, per-entry delete, clear all, and 503 unavailable handling.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { computeBoundedLineDiff, MAX_DIFF_TOTAL_LINES } from './sourceFilterLineDiff';
import { SettingsSourceFilterLogPage } from './SourceFilterLogPage';
import type { RewriteLogEntry, RewriteLogMetadata } from './sourceFilterApi';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

const SAMPLE_ENTRIES: RewriteLogMetadata[] = [
  {
    id: 'log_1',
    created_at: '2026-12-12T10:00:00Z',
    tool: 'web_fetch',
    hook: 'after_fetch',
    session_id: 'ses_demo_1',
    turn_id: 'turn_1',
    call_ref: null,
    model: 'deepseek-v4-flash',
    effort: 'low',
    elapsed_ms: 14_200,
    outcome: 'rewritten',
    reason: null,
    usage: null,
    truncated: false,
  },
  {
    id: 'log_2',
    created_at: '2026-12-12T09:50:00Z',
    tool: 'bash',
    hook: 'after_bash',
    session_id: 'ses_demo_1',
    turn_id: 'turn_2',
    call_ref: 'call_2',
    model: 'deepseek-v4-flash',
    effort: null,
    elapsed_ms: 8_500,
    outcome: 'failed_blocked',
    reason: 'invalid_reply',
    usage: null,
    truncated: false,
  },
];

const SAMPLE_DETAILS: Record<string, RewriteLogEntry> = {
  log_1: {
    ...SAMPLE_ENTRIES[0],
    original_text: 'header\nlimit: 100\nfooter',
    rewritten_text: 'header\nlimit: 1000\nfooter',
  },
  log_2: {
    ...SAMPLE_ENTRIES[1],
    original_text: 'raw stdout',
    rewritten_text: null,
  },
};

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

async function renderLogPage(initialPath = '/settings/experimental/source-filter/log', lng: 'zh' | 'en' = 'zh') {
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={[initialPath]}>
        <Routes>
          <Route path="/settings/experimental/source-filter/log" element={<SettingsSourceFilterLogPage />} />
          <Route path="/settings/experimental/source-filter/log/:entryId" element={<SettingsSourceFilterLogPage />} />
        </Routes>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe('computeBoundedLineDiff', () => {
  it('folds long unchanged runs and aligns changed lines side by side', () => {
    const pad = Array.from({ length: 12 }, (_, i) => `same line ${i + 1}`);
    const before = ['top', ...pad, 'limit 100', 'bottom'].join('\n');
    const after = ['top', ...pad, 'limit 1000', 'bottom'].join('\n');
    const result = computeBoundedLineDiff(before, after);

    expect(result.tooLarge).toBe(false);
    expect(result.hasChanges).toBe(true);
    expect(result.unified.some((item) => item.kind === 'fold')).toBe(true);
    expect(result.sideBySide.some((row) => row.kind === 'change' && row.before === 'limit 100' && row.after === 'limit 1000')).toBe(true);
  });

  it('falls back immediately without freezing when entries exceed the line cap', () => {
    const big = Array.from({ length: MAX_DIFF_TOTAL_LINES }, (_, i) => `line ${i}`).join('\n');
    const started = performance.now();
    const result = computeBoundedLineDiff(big, `${big}\nextra`);
    const elapsed = performance.now() - started;

    expect(result.tooLarge).toBe(true);
    expect(result.hasChanges).toBe(true);
    expect(elapsed).toBeLessThan(200);
  });
});

describe('SettingsSourceFilterLogPage', () => {
  it('renders list, filters by outcome, shows failed reason card, and deletes one entry', async () => {
    const calls: string[] = [];
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${path}`);
      if (path === '/api/settings/experimental/source-filter') {
        return jsonResponse({ ok: true, enabled: true, mode: 'simple', dir: '', hooks: {}, scope: 'all', session_ids: [], selected_sessions: [] });
      }
      if (path.startsWith('/api/settings/experimental/source-filter/log/log_2') && init?.method === 'DELETE') {
        return jsonResponse({ ok: true, deleted: 1 });
      }
      if (path === '/api/settings/experimental/source-filter/log/log_1') {
        return jsonResponse({ ok: true, contract_version: 1, entry: SAMPLE_DETAILS.log_1 });
      }
      if (path === '/api/settings/experimental/source-filter/log/log_2') {
        return jsonResponse({ ok: true, contract_version: 1, entry: SAMPLE_DETAILS.log_2 });
      }
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        const filtered = path.includes('outcome=failed_blocked') ? [SAMPLE_ENTRIES[1]] : SAMPLE_ENTRIES;
        return jsonResponse({
          ok: true,
          contract_version: 1,
          entries: filtered,
          next_cursor: null,
          count: filtered.length,
          bytes: 4096,
          max_entries: 200,
          max_days: 7,
        });
      }
      return jsonResponse({ ok: false }, 404);
    });

    await renderLogPage('/settings/experimental/source-filter/log/log_2', 'zh');
    await screen.findByText(/模型回复不是合法格式，已拦下这次调用，原文没有交给 Agent/);
    await screen.findByText('可以调整改写要求后再试。');
    await screen.findByText(/它不是隔离锁/);
    await screen.findByText('raw stdout');

    fireEvent.click(screen.getByRole('button', { name: '删除这条' }));
    await waitFor(() => {
      expect(calls).toContain('DELETE /api/settings/experimental/source-filter/log/log_2');
    });
  });

  it('localizes effort labels, includes failed_passed filter, and keeps clear dialog open on clear failure', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') {
        return jsonResponse({
          ok: true,
          enabled: true,
          mode: 'simple',
          dir: '',
          hooks: {},
          scope: 'selected',
          session_ids: ['ses_demo_1'],
          selected_sessions: [{ id: 'ses_demo_1', title: '已删会话', status: 'unavailable' }],
        });
      }
      if (path === '/api/settings/experimental/source-filter/log' && init?.method === 'DELETE') {
        return jsonResponse({ ok: false, error: 'clear_failed' }, 500);
      }
      if (path === '/api/settings/experimental/source-filter/log/log_1') {
        return jsonResponse({ ok: true, contract_version: 1, entry: SAMPLE_DETAILS.log_1 });
      }
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        return jsonResponse({
          ok: true,
          contract_version: 1,
          entries: SAMPLE_ENTRIES,
          next_cursor: null,
          count: 2,
          bytes: 4096,
          max_entries: 200,
          max_days: 7,
        });
      }
      return jsonResponse({ ok: false }, 404);
    });

    await renderLogPage('/settings/experimental/source-filter/log/log_1', 'zh');
    await screen.findByText('低');
    expect(screen.queryByText('low')).toBeNull();
    // Deleted/unavailable session renders plain text rather than a dead /chat link.
    expect(screen.queryByRole('link', { name: /已删会话/ })).toBeNull();
    await screen.findByText('会话「已删会话」');

    // Navigate to list page to verify failed_passed filter and clear-failure dialog behavior.
    cleanup();
    await renderLogPage('/settings/experimental/source-filter/log', 'zh');
    await screen.findByRole('tab', { name: '失败·已放行' });
    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    fireEvent.click(screen.getByRole('button', { name: '确认清空' }));
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe('没能清空记录，记录还在。请重试。');
    // Existing list rows remain intact on clear failure.
    expect(screen.getByText('网页读取')).toBeTruthy();
  });

  it('keeps an in-flight detail fetch alive when clear-all fails', async () => {
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: true,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    try {
      let resolveDetail: ((value: Response) => void) | null = null;
      let detailSignal: AbortSignal | undefined;
      apiFetch.mockImplementation((path: string, init?: RequestInit) => {
        if (path === '/api/settings/experimental/source-filter') {
          return Promise.resolve(jsonResponse({ ok: true, enabled: true, mode: 'simple', dir: '', hooks: {}, scope: 'all', session_ids: [], selected_sessions: [] }));
        }
        if (path === '/api/settings/experimental/source-filter/log' && init?.method === 'DELETE') {
          return Promise.resolve(jsonResponse({ ok: false, error: 'clear_failed' }, 500));
        }
        if (path === '/api/settings/experimental/source-filter/log/log_1') {
          detailSignal = init?.signal ?? undefined;
          return new Promise<Response>((resolve) => {
            resolveDetail = resolve;
          });
        }
        return Promise.resolve(jsonResponse({
          ok: true,
          contract_version: 1,
          entries: SAMPLE_ENTRIES,
          next_cursor: null,
          count: 2,
          bytes: 4096,
          max_entries: 200,
          max_days: 7,
        }));
      });

      await renderLogPage('/settings/experimental/source-filter/log', 'zh');
      await screen.findByText('网页读取');
      await waitFor(() => expect(resolveDetail).not.toBeNull());

      // Confirm clear while detail fetch is still pending, and let DELETE fail.
      fireEvent.click(screen.getByRole('button', { name: '清空' }));
      fireEvent.click(screen.getByRole('button', { name: '确认清空' }));
      await screen.findByRole('alert');
      expect(detailSignal?.aborted).toBe(false);
      fireEvent.click(screen.getByRole('button', { name: '取消' }));

      // Detail fetch was not aborted and resolves cleanly without getting stuck on a spinner.
      resolveDetail!(jsonResponse({ ok: true, contract_version: 1, entry: SAMPLE_DETAILS.log_1 }));
      await screen.findByText(/limit: 1000/);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it('discards stale load-more pagination responses when the outcome filter changes', async () => {
    let resolveLoadMore: ((value: Response) => void) | null = null;
    let loadMoreSignal: AbortSignal | undefined;

    apiFetch.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') {
        return Promise.resolve(jsonResponse({ ok: true, enabled: true, mode: 'simple', dir: '', hooks: {}, scope: 'all', session_ids: [], selected_sessions: [] }));
      }
      if (path.includes('cursor=page2')) {
        loadMoreSignal = init?.signal ?? undefined;
        return new Promise<Response>((resolve) => {
          resolveLoadMore = resolve;
        });
      }
      if (path.includes('outcome=failed_blocked')) {
        return Promise.resolve(jsonResponse({
          ok: true,
          contract_version: 1,
          entries: [SAMPLE_ENTRIES[1]],
          next_cursor: null,
          count: 1,
          bytes: 512,
          max_entries: 200,
          max_days: 7,
        }));
      }
      if (path.startsWith('/api/settings/experimental/source-filter/log/log_')) {
        const id = path.endsWith('log_2') ? 'log_2' : 'log_1';
        return Promise.resolve(jsonResponse({ ok: true, contract_version: 1, entry: SAMPLE_DETAILS[id] }));
      }
      return Promise.resolve(jsonResponse({
        ok: true,
        contract_version: 1,
        entries: [SAMPLE_ENTRIES[0]],
        next_cursor: 'page2',
        count: 2,
        bytes: 4096,
        max_entries: 200,
        max_days: 7,
      }));
    });

    await renderLogPage('/settings/experimental/source-filter/log', 'en');
    const loadMoreBtn = await screen.findByRole('button', { name: 'Load more' });
    fireEvent.click(loadMoreBtn);
    await waitFor(() => expect(resolveLoadMore).not.toBeNull());

    // Switch filter before the load-more request resolves.
    fireEvent.click(screen.getByRole('tab', { name: 'Failed · blocked' }));
    await screen.findByText('Command');
    expect(loadMoreSignal?.aborted).toBe(true);

    // Resolving the aborted stale request must not overwrite the Blocked list.
    resolveLoadMore!(jsonResponse({
      ok: true,
      contract_version: 1,
      entries: [SAMPLE_ENTRIES[0]],
      next_cursor: null,
      count: 2,
      bytes: 4096,
      max_entries: 200,
      max_days: 7,
    }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByText('Command')).toBeTruthy();
    expect(screen.queryByText('Web fetch')).toBeNull();

    // Switching back to All must leave Load more enabled (never stuck spinning).
    fireEvent.click(screen.getByRole('tab', { name: 'All' }));
    const restoredLoadMore = await screen.findByRole('button', { name: 'Load more' }) as HTMLButtonElement;
    expect(restoredLoadMore.disabled).toBe(false);
  });

  it('surfaces a friendly message when 503 unavailable and still allows clearing retained files', async () => {
    const calls: string[] = [];
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${path}`);
      if (path === '/api/settings/experimental/source-filter') {
        return jsonResponse({ ok: true, enabled: true, mode: 'simple', dir: '', hooks: {}, scope: 'all', session_ids: [], selected_sessions: [] });
      }
      if (path === '/api/settings/experimental/source-filter/log' && init?.method === 'DELETE') {
        return jsonResponse({ ok: true, deleted: 0 });
      }
      return jsonResponse({ ok: false, error: 'source_filter_log_unavailable' }, 503);
    });

    await renderLogPage('/settings/experimental/source-filter/log', 'en');
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe(
      "The rewrite log can't be opened right now. Rewriting itself is not affected. Refresh in a moment; if it keeps failing, restart Avibe.",
    );

    const clearBtn = screen.getByRole('button', { name: 'Clear' }) as HTMLButtonElement;
    expect(clearBtn.disabled).toBe(false);
    fireEvent.click(clearBtn);
    await screen.findByText(/Locally retained rewrite log files will be permanently deleted/);
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    await waitFor(() => {
      expect(calls).toContain('DELETE /api/settings/experimental/source-filter/log');
    });
  });

  it('associates the cleared list with the active filter when Clear finishes before a switched filter request resolves', async () => {
    let resolveFilteredList: ((value: Response) => void) | null = null;
    apiFetch.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') {
        return Promise.resolve(jsonResponse({ ok: true, enabled: true, mode: 'simple', dir: '', hooks: {}, scope: 'all', session_ids: [], selected_sessions: [] }));
      }
      if (path === '/api/settings/experimental/source-filter/log' && init?.method === 'DELETE') {
        return Promise.resolve(jsonResponse({ ok: true, deleted: 2 }));
      }
      if (path.includes('outcome=failed_blocked')) {
        return new Promise<Response>((resolve) => {
          resolveFilteredList = resolve;
        });
      }
      return Promise.resolve(jsonResponse({
        ok: true,
        contract_version: 1,
        entries: SAMPLE_ENTRIES,
        next_cursor: null,
        count: 2,
        bytes: 4096,
        max_entries: 200,
        max_days: 7,
      }));
    });

    await renderLogPage('/settings/experimental/source-filter/log', 'zh');
    await screen.findByText('网页读取');

    // Switch filter so the new filter's list request stays pending, then confirm Clear.
    fireEvent.click(screen.getByRole('tab', { name: '失败·已拦下' }));
    await waitFor(() => expect(resolveFilteredList).not.toBeNull());

    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    fireEvent.click(screen.getByRole('button', { name: '确认清空' }));

    // Cleared state must bind to the active filter and show the empty state (never hang on a spinner).
    await screen.findByText('当前筛选条件下没有记录。');
    expect(screen.queryByText('正在加载改写详情…')).toBeNull();
  });

  it('hides summaryEmpty on initial 500 failure and recovers on Retry', async () => {
    let attempts = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/source-filter') {
        return jsonResponse({ ok: true, enabled: true, mode: 'simple', dir: '', hooks: {}, scope: 'all', session_ids: [], selected_sessions: [] });
      }
      attempts += 1;
      if (attempts === 1) {
        return jsonResponse({ ok: false, error: 'internal' }, 500);
      }
      return jsonResponse({
        ok: true,
        contract_version: 1,
        entries: SAMPLE_ENTRIES,
        next_cursor: null,
        count: 2,
        bytes: 4096,
        max_entries: 200,
        max_days: 7,
      });
    });

    await renderLogPage('/settings/experimental/source-filter/log', 'en');
    await screen.findByRole('alert');
    expect(screen.queryByText('No records yet')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Web fetch')).toBeTruthy();
  });
});
