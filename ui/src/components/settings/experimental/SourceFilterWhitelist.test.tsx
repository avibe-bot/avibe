/* @vitest-environment jsdom */

// Focused contract tests for Settings › Experimental › Information cocoon session scope & picker:
// partial PUT payloads, serialized mutations, selected vs eligible counts, pagination-independent
// drafts, non-Vibey disabling, archived/unavailable removal, and EN/ZH copy parity.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { SettingsExperimentalPage, SettingsSourceFilterPage } from './SettingsExperimentalPages';
import type { SourceFilterScope, SourceFilterSessionEntry, SourceFilterStatus } from './sourceFilterApi';

const { apiFetch, launchApp } = vi.hoisted(() => ({ apiFetch: vi.fn(), launchApp: vi.fn() }));

vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => launchApp }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
// Isolate both native and fallback clipboard paths at their shared entry point.
vi.mock('@/lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/utils')>(),
  copyTextToClipboard: vi.fn(async () => true),
}));

const HOOKS: SourceFilterStatus['hooks'] = {
  before_search: { found: true, last_failure: null, last_block: null },
  after_search: { found: false, last_failure: null, last_block: null },
  before_fetch: { found: false, last_failure: null, last_block: null },
  after_fetch: { found: false, last_failure: null, last_block: null },
  after_read: { found: false, last_failure: null, last_block: null },
  after_bash: { found: false, last_failure: null, last_block: null },
};

function makeEntry(overrides: Partial<SourceFilterSessionEntry> & { id: string }): SourceFilterSessionEntry {
  return {
    title: 'Sample session',
    backend: 'vibey',
    agent_name: 'vibey',
    kind: 'project',
    scope_id: 'avibe::project::proj_1',
    scope_label: 'Market Research',
    platform: 'avibe',
    last_active_at: '2026-11-29T12:00:00Z',
    visibility: 'foreground',
    status: 'active',
    selectable: true,
    inactive_reason: null,
    ...overrides,
  };
}

function makeStatus(overrides: Partial<SourceFilterStatus> = {}): SourceFilterStatus & { ok: true } {
  const selected = overrides.selected_sessions ?? [];
  const ids = overrides.session_ids ?? selected.map((entry) => entry.id);
  const eligible = overrides.eligible_count ?? selected.filter(
    (entry) => entry.selectable && entry.status === 'active' && entry.inactive_reason === null,
  ).length;
  return {
    ok: true,
    enabled: true,
    mode: 'scripts',
    simple: {
      tools: ['web_search', 'web_fetch'],
      model: '',
      effort: null,
      prompt: '',
      on_failure: 'block',
    },
    simple_ready: false,
    x_search_supported: true,
    dir: '/home/demo/.avibe/hooks/source_filter',
    hooks: HOOKS,
    scope: 'selected',
    session_ids: ids,
    selected_sessions: selected,
    selected_count: overrides.selected_count ?? ids.length,
    eligible_count: eligible,
    ...overrides,
  };
}

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

async function renderPage(lng: 'zh' | 'en', detail = true) {
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>
        {detail ? <SettingsSourceFilterPage /> : <SettingsExperimentalPage />}
      </MemoryRouter>
    </I18nextProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  launchApp.mockReset();
});

describe('Experimental list scope badge (selected vs eligible)', () => {
  it.each([
    { lng: 'zh' as const, enabled: false, scope: 'selected' as SourceFilterScope, selected: 2, eligible: 2, expected: '关闭' },
    { lng: 'zh' as const, enabled: true, scope: 'all' as SourceFilterScope, selected: 0, eligible: 0, expected: '已开启 · 所有会话' },
    { lng: 'zh' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 0, eligible: 0, expected: '已开启 · 未选会话' },
    { lng: 'zh' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 1, eligible: 0, expected: '已开启 · 0 个生效' },
    { lng: 'zh' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 3, eligible: 2, expected: '已开启 · 2 个会话' },
    { lng: 'en' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 0, eligible: 0, expected: 'On · No sessions' },
    { lng: 'en' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 2, eligible: 0, expected: 'On · 0 active' },
    { lng: 'en' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 3, eligible: 1, expected: 'On · 1 session' },
    { lng: 'en' as const, enabled: true, scope: 'selected' as SourceFilterScope, selected: 3, eligible: 2, expected: 'On · 2 sessions' },
  ])('renders $expected ($lng, enabled=$enabled, scope=$scope, $selected/$eligible)', async ({ lng, enabled, scope, selected, eligible, expected }) => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/restore-points') return jsonResponse({ enabled: false });
      if (path === '/api/settings/experimental/context-rewrite') return jsonResponse({ enabled: false });
      if (path === '/api/settings/experimental/mailbox') {
        return jsonResponse({ enabled: false, line: null, seen: null, working: false, result: null });
      }
      return jsonResponse(makeStatus({
        enabled,
        scope,
        selected_count: selected,
        eligible_count: eligible,
      }));
    });
    await renderPage(lng, false);
    await screen.findByText(expected);
  });
});

describe('Detail page scope, empty state, remembered state, and partial PUTs', () => {
  it.each([
    { lng: 'zh' as const, emptyTitle: '还没选会话，暂不生效', chooseBtn: '选择会话' },
    { lng: 'en' as const, emptyTitle: 'No sessions selected yet, so nothing changes', chooseBtn: 'Choose sessions' },
  ])('renders finalized empty state without duplicate choose button ($lng)', async ({ lng, emptyTitle, chooseBtn }) => {
    apiFetch.mockResolvedValueOnce(jsonResponse(makeStatus({ enabled: true, scope: 'selected' })));
    await renderPage(lng, true);
    await screen.findByText(emptyTitle);
    expect(screen.getAllByRole('button', { name: chooseBtn })).toHaveLength(1);
  });

  it('shows remembered selection count with active breakdown while master switch is off', async () => {
    const active = makeEntry({ id: 'ses_a', title: 'Alpha' });
    const archived = makeEntry({
      id: 'ses_b',
      title: 'Old Alpha',
      status: 'archived',
      selectable: false,
      inactive_reason: 'archived',
    });
    apiFetch.mockResolvedValueOnce(jsonResponse(makeStatus({
      enabled: false,
      scope: 'selected',
      selected_sessions: [active, archived],
    })));
    await renderPage('zh', true);
    await screen.findByText('已记住 2 个选中的会话（其中 1 个生效），重新开启后沿用；关闭期间不影响任何会话。');
  });

  it.each([
    {
      selected: [makeEntry({ id: 'ses_arch', title: 'Archived solo', status: 'archived', selectable: false, inactive_reason: 'archived' })],
      expected: '1 selected session (0 active) is remembered for when you turn this back on. No sessions are affected while off.',
    },
    {
      selected: [
        makeEntry({ id: 'ses_a', title: 'Alpha' }),
        makeEntry({ id: 'ses_arch', title: 'Archived', status: 'archived', selectable: false, inactive_reason: 'archived' }),
      ],
      expected: '2 selected sessions (1 active) are remembered for when you turn this back on. No sessions are affected while off.',
    },
  ])('uses grammatical English singular/plural for remembered inactive selections ($expected)', async ({ selected, expected }) => {
    apiFetch.mockResolvedValueOnce(jsonResponse(makeStatus({
      enabled: false,
      scope: 'selected',
      selected_sessions: selected,
    })));
    await renderPage('en', true);
    await screen.findByText(expected);
  });

  it('shows distinct save-failure copy (not load-failure) when scope switch or summary × fails', async () => {
    const first = makeEntry({ id: 'ses_1', title: 'Competitor research' });
    apiFetch
      .mockResolvedValueOnce(jsonResponse(makeStatus({ enabled: true, scope: 'selected', selected_sessions: [first] })))
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'internal_error' }, 500))
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'internal_error' }, 500));

    await renderPage('en', true);
    await screen.findByText('1 session selected');

    fireEvent.click(screen.getByRole('radio', { name: 'All sessions' }));
    const scopeAlert = await screen.findByRole('alert');
    expect(scopeAlert.textContent).toBe("Couldn't save information cocoon settings. Try again.");

    fireEvent.click(screen.getByRole('button', { name: 'Remove Competitor research' }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(3));
    expect(screen.getByRole('alert').textContent).toBe("Couldn't save information cocoon settings. Try again.");
  });

  it('sends only `{ scope }` on scope switch and only `{ session_ids }` on summary × removal', async () => {
    const first = makeEntry({ id: 'ses_1', title: 'Competitor research' });
    const archived = makeEntry({
      id: 'ses_2',
      title: 'Legacy report',
      status: 'archived',
      selectable: false,
      inactive_reason: 'archived',
    });
    const initial = makeStatus({ enabled: true, scope: 'selected', selected_sessions: [first, archived] });
    const afterRemove = makeStatus({ enabled: true, scope: 'selected', selected_sessions: [first] });
    const afterAll = makeStatus({ enabled: true, scope: 'all', selected_sessions: [first] });

    apiFetch
      .mockResolvedValueOnce(jsonResponse(initial))
      .mockResolvedValueOnce(jsonResponse(afterRemove))
      .mockResolvedValueOnce(jsonResponse(afterAll));

    await renderPage('en', true);
    await screen.findByText('2 selected (1 active)');
    await screen.findByText('Archived');

    fireEvent.click(screen.getByRole('button', { name: 'Remove Legacy report' }));
    await screen.findByText('1 session selected');
    expect(apiFetch.mock.calls[1]).toEqual([
      '/api/settings/experimental/source-filter',
      expect.objectContaining({ method: 'PUT', body: JSON.stringify({ session_ids: ['ses_1'] }) }),
    ]);

    fireEvent.click(screen.getByRole('radio', { name: 'All sessions' }));
    await screen.findByText(/All Vibey sessions \(including new ones\)/);
    expect(apiFetch.mock.calls[2]).toEqual([
      '/api/settings/experimental/source-filter',
      expect.objectContaining({ method: 'PUT', body: JSON.stringify({ scope: 'all' }) }),
    ]);
  });

  it('serializes overlapping mutations so canonical responses never arrive out of order', async () => {
    const one = makeEntry({ id: 'ses_1', title: 'One' });
    const two = makeEntry({ id: 'ses_2', title: 'Two' });
    const initial = makeStatus({ enabled: true, scope: 'selected', selected_sessions: [one, two] });
    let resolveFirst!: (res: Response) => void;
    let resolveSecond!: (res: Response) => void;

    apiFetch
      .mockResolvedValueOnce(jsonResponse(initial))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveFirst = resolve; }))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveSecond = resolve; }));

    await renderPage('en', true);
    await screen.findByText('2 sessions selected');

    // Trigger scope switch; while it is in flight, disable controls guard against stale concurrent writes.
    fireEvent.click(screen.getByRole('radio', { name: 'All sessions' }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    expect((screen.getByRole('radio', { name: 'Selected sessions' }) as HTMLButtonElement).disabled).toBe(true);

    await act(async () => {
      resolveFirst(jsonResponse(makeStatus({ enabled: true, scope: 'all', selected_sessions: [one, two] })));
    });
    await screen.findByText(/All Vibey sessions/);

    // Now switch back to selected and verify the second serialized PUT fires cleanly afterwards.
    fireEvent.click(screen.getByRole('radio', { name: 'Selected sessions' }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(3));
    expect(apiFetch.mock.calls[2][1]).toMatchObject({ method: 'PUT', body: JSON.stringify({ scope: 'selected' }) });
    await act(async () => {
      resolveSecond(jsonResponse(initial));
    });
    await screen.findByText('2 sessions selected');
  });
});

describe('Session whitelist picker dialog contract', () => {
  it('preserves selections across search, pagination, background toggle, no-results, and sends only session_ids on Save', async () => {
    const savedActive = makeEntry({ id: 'ses_saved_1', title: 'Q4 research', scope_label: 'Market' });
    const savedArchived = makeEntry({
      id: 'ses_saved_arch',
      title: 'Old Q3 notes',
      status: 'archived',
      selectable: false,
      inactive_reason: 'archived',
    });
    const recentPage1 = makeEntry({ id: 'ses_recent_1', title: 'Q4 research', scope_label: 'Product' });
    const recentPage2 = makeEntry({ id: 'ses_recent_2', title: 'Bot radar', kind: 'bot', scope_label: null });
    const bgMatch = makeEntry({
      id: 'ses_bg_1',
      title: 'Daily digest',
      kind: 'background',
      visibility: 'background',
    });
    const claudeMatch = makeEntry({
      id: 'ses_cc_1',
      title: 'Q4 research scripts',
      backend: 'claude',
      agent_name: 'claude',
      selectable: false,
      inactive_reason: 'unsupported_backend',
    });

    const initial = makeStatus({
      enabled: true,
      scope: 'selected',
      selected_sessions: [savedActive, savedArchived],
    });

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter' && !init?.method) {
        return jsonResponse(initial);
      }
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { session_ids: string[] };
        const lookup = new Map([savedActive, savedArchived, recentPage1, recentPage2, bgMatch].map((e) => [e.id, e]));
        const nextSelected = body.session_ids.map((id) => lookup.get(id)!).filter(Boolean);
        return jsonResponse(makeStatus({ enabled: true, scope: 'selected', selected_sessions: nextSelected }));
      }
      if (path.startsWith('/api/settings/experimental/source-filter/sessions?')) {
        const url = new URL(path, 'http://fixture');
        const q = url.searchParams.get('q') ?? '';
        const includeBg = url.searchParams.get('include_background') === 'true';
        const page = Number(url.searchParams.get('page') ?? '1');
        if (!q && !includeBg && page === 1) {
          return jsonResponse({ ok: true, sessions: [savedActive, recentPage1], next_page: 2 });
        }
        if (!q && !includeBg && page === 2) {
          return jsonResponse({ ok: true, sessions: [recentPage2], next_page: null });
        }
        if (q === 'Q4') {
          return jsonResponse({ ok: true, sessions: [savedActive, recentPage1, claudeMatch], next_page: null });
        }
        if (q === 'missing-xyz') {
          return jsonResponse({ ok: true, sessions: [], next_page: null });
        }
        if (includeBg) {
          return jsonResponse({ ok: true, sessions: [recentPage1, bgMatch], next_page: null });
        }
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderPage('zh', true);
    await screen.findByText('已选 2 个（1 个生效）');

    // Open picker: pinned Selected(2) shows saved active + saved archived (both uncheckable).
    fireEvent.click(screen.getByRole('button', { name: '选择会话' }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('已选（2）');
    await within(dialog).findByText('ses_recent_1');

    // Uncheck the archived saved item (allowed to remove) and load page 2.
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /Old Q3 notes/ }));
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('已选 1 个');

    fireEvent.click(within(dialog).getByRole('button', { name: '加载更多' }));
    await within(dialog).findByText('Bot radar');
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /Bot radar/ }));
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('已选 2 个');

    // Search "Q4": matching non-Vibey Claude Code row must be disabled and non-selectable.
    const searchInput = within(dialog).getByRole('textbox', { name: '搜索会话' });
    fireEvent.change(searchInput, { target: { value: 'Q4' } });
    const claudeRow = await within(dialog).findByRole('checkbox', { name: /Q4 research scripts/ });
    expect((claudeRow as HTMLButtonElement).disabled).toBe(true);
    expect(claudeRow.textContent).toContain('Claude Code · 仅支持 Vibey');
    fireEvent.click(claudeRow);
    // Count stays 2 (including Bot radar from page 2, which is not in the "Q4" search result!).
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('已选 2 个');

    // Search with no results: Chinese copy states selections stay checked, count remains 2.
    fireEvent.change(searchInput, { target: { value: 'missing-xyz' } });
    await within(dialog).findByText('没有找到匹配「missing-xyz」的会话');
    await within(dialog).findByText(/已勾选的会话保持勾选/);
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('已选 2 个');

    // Clear search (using the empty-state button; the search input also has an inline clear icon) and toggle background on.
    const clearButtons = within(dialog).getAllByRole('button', { name: '清空搜索' });
    fireEvent.click(clearButtons[clearButtons.length - 1]);
    fireEvent.click(within(dialog).getByRole('switch', { name: '包含后台会话' }));
    await within(dialog).findByText('Daily digest');
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /Daily digest/ }));
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('已选 3 个');

    // Save sends ONLY `{ session_ids }` with all 3 preserved IDs (including Bot radar off-page).
    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    const putCall = apiFetch.mock.calls.find(([, init]) => init?.method === 'PUT');
    expect(putCall).toBeDefined();
    expect(JSON.parse(String(putCall![1].body))).toEqual({
      session_ids: ['ses_saved_1', 'ses_recent_2', 'ses_bg_1'],
    });
    await screen.findByText('已选 3 个会话');
  });

  it('sends no PUT on cancel, shows actionable stale copy + reloads candidates on 400 invalid_parameter, and shows save-failed copy on 500', async () => {
    const saved = makeEntry({ id: 'ses_1', title: 'Alpha' });
    const other = makeEntry({ id: 'ses_2', title: 'Beta' });
    let sessionsFetchCount = 0;
    let putCount = 0;

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter' && !init?.method) {
        return jsonResponse(makeStatus({ enabled: true, scope: 'selected', selected_sessions: [saved] }));
      }
      if (path.startsWith('/api/settings/experimental/source-filter/sessions?')) {
        sessionsFetchCount += 1;
        return jsonResponse({ ok: true, sessions: [saved, other], next_page: null });
      }
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        putCount += 1;
        if (putCount === 1) return jsonResponse({ ok: false, error: 'invalid_parameter' }, 400);
        return jsonResponse({ ok: false, error: 'internal_error' }, 500);
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderPage('en', true);
    await screen.findByText('1 session selected');

    // Open, check Beta, then Cancel -> zero PUTs.
    fireEvent.click(screen.getByRole('button', { name: 'Choose sessions' }));
    let dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('checkbox', { name: /Beta/ }));
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('2 selected');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(apiFetch.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(0);

    // Reopen (draft resets to saved Alpha only), check Beta, Save -> 400 keeps dialog & draft open,
    // displays actionable stale-selection wording, and reloads page 1 of candidates.
    fireEvent.click(screen.getByRole('button', { name: 'Choose sessions' }));
    dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('1 selected');
    fireEvent.click(await within(dialog).findByRole('checkbox', { name: /Beta/ }));
    const fetchesBeforeSave = sessionsFetchCount;
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    const staleAlert = await within(dialog).findByRole('alert');
    expect(staleAlert.textContent).toBe('One of the checked sessions can no longer be selected. Search again and try saving.');
    expect(within(dialog).getByTestId('source-filter-picker-count').textContent).toBe('2 selected');
    await waitFor(() => expect(sessionsFetchCount).toBe(fetchesBeforeSave + 1));

    // A non-400 failure shows generic save-failed copy (not load-failed copy).
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toBe("Couldn't save. Try again."));

    // Cancelling after a failed dialog Save must not leave a stale error banner on the page.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it.each([
    { lng: 'zh' as const, choose: '选择会话', searchLabel: '搜索会话', heading: '暂不可选（2）', unavailableBadge: '不可用' },
    { lng: 'en' as const, choose: 'Choose sessions', searchLabel: 'Search sessions', heading: "Can't be selected (2)", unavailableBadge: 'Unavailable' },
  ])('groups unavailable Vibey rows and non-Vibey rows under neutral non-selectable heading ($lng)', async ({ lng, choose, searchLabel, heading, unavailableBadge }) => {
    const unavailableVibey = makeEntry({
      id: 'ses_unavail_vibey',
      title: 'Q4 disabled agent',
      backend: 'vibey',
      agent_name: 'vibey',
      status: 'active',
      selectable: false,
      inactive_reason: 'unavailable',
    });
    const claudeRow = makeEntry({
      id: 'ses_cc_2',
      title: 'Q4 claude notes',
      backend: 'claude',
      agent_name: 'claude',
      status: 'active',
      selectable: false,
      inactive_reason: 'unsupported_backend',
    });

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter' && !init?.method) {
        return jsonResponse(makeStatus({ enabled: true, scope: 'selected' }));
      }
      if (path.startsWith('/api/settings/experimental/source-filter/sessions?')) {
        const q = new URL(path, 'http://fixture').searchParams.get('q') ?? '';
        return jsonResponse({ ok: true, sessions: q === 'Q4' ? [unavailableVibey, claudeRow] : [], next_page: null });
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderPage(lng, true);
    fireEvent.click(await screen.findByRole('button', { name: choose }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByRole('textbox', { name: searchLabel }), { target: { value: 'Q4' } });

    await within(dialog).findByText(heading);
    const vibeyDisabled = await within(dialog).findByRole('checkbox', { name: /Q4 disabled agent/ });
    expect((vibeyDisabled as HTMLButtonElement).disabled).toBe(true);
    expect(vibeyDisabled.textContent).toContain(unavailableBadge);
    expect(within(dialog).queryByText(/非 Vibey 后端|non-Vibey/i)).toBeNull();
  });

  it('ignores stale out-of-order search responses when a newer query resolves first', async () => {
    const initialEntry = makeEntry({ id: 'ses_init', title: 'Initial list item' });
    const staleEntry = makeEntry({ id: 'ses_stale', title: 'Stale Alpha Match' });
    const freshEntry = makeEntry({ id: 'ses_fresh', title: 'Fresh Beta Match' });
    let resolveAlpha!: (res: Response) => void;

    apiFetch.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter' && !init?.method) {
        return Promise.resolve(jsonResponse(makeStatus({ enabled: true, scope: 'selected' })));
      }
      if (path.startsWith('/api/settings/experimental/source-filter/sessions?')) {
        const url = new URL(path, 'http://fixture');
        const q = url.searchParams.get('q') ?? '';
        if (q === '') {
          return Promise.resolve(jsonResponse({ ok: true, sessions: [initialEntry], next_page: null }));
        }
        if (q === 'Alpha') {
          return new Promise<Response>((resolve) => { resolveAlpha = resolve; });
        }
        if (q === 'Beta') {
          return Promise.resolve(jsonResponse({ ok: true, sessions: [freshEntry], next_page: null }));
        }
      }
      return Promise.reject(new Error(`Unexpected request: ${path}`));
    });

    await renderPage('en', true);
    fireEvent.click(await screen.findByRole('button', { name: 'Choose sessions' }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Initial list item');

    const searchInput = within(dialog).getByRole('textbox', { name: 'Search sessions' });
    fireEvent.change(searchInput, { target: { value: 'Alpha' } });
    await waitFor(() => expect(resolveAlpha).toBeTypeOf('function'));

    // Newer query resolves first while Alpha is still pending.
    fireEvent.change(searchInput, { target: { value: 'Beta' } });
    // Immediately during the 200ms debounce window, Alpha is already invalidated: resolving it now
    // must NOT render Stale Alpha Match under the Beta query.
    await act(async () => {
      resolveAlpha(jsonResponse({ ok: true, sessions: [staleEntry], next_page: null }));
    });
    expect(within(dialog).queryByText('Stale Alpha Match')).toBeNull();
    expect(within(dialog).queryByText('Initial list item')).toBeNull();

    // Once Beta finishes after debounce, only Beta's results appear.
    await within(dialog).findByText('Fresh Beta Match');
    expect(within(dialog).queryByText('Stale Alpha Match')).toBeNull();
  });

  it('clears previous search candidates immediately when the query changes during debounce', async () => {
    const initialEntry = makeEntry({ id: 'ses_init', title: 'Initial list item' });
    const alphaEntry = makeEntry({ id: 'ses_alpha', title: 'Alpha Only Match' });
    let resolveBeta!: (res: Response) => void;

    apiFetch.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter' && !init?.method) {
        return Promise.resolve(jsonResponse(makeStatus({ enabled: true, scope: 'selected' })));
      }
      if (path.startsWith('/api/settings/experimental/source-filter/sessions?')) {
        const url = new URL(path, 'http://fixture');
        const q = url.searchParams.get('q') ?? '';
        if (q === '') return Promise.resolve(jsonResponse({ ok: true, sessions: [initialEntry], next_page: null }));
        if (q === 'Alpha') return Promise.resolve(jsonResponse({ ok: true, sessions: [alphaEntry], next_page: null }));
        if (q === 'Beta') return new Promise<Response>((resolve) => { resolveBeta = resolve; });
      }
      return Promise.reject(new Error(`Unexpected request: ${path}`));
    });

    await renderPage('en', true);
    fireEvent.click(await screen.findByRole('button', { name: 'Choose sessions' }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Initial list item');

    const searchInput = within(dialog).getByRole('textbox', { name: 'Search sessions' });
    fireEvent.change(searchInput, { target: { value: 'Alpha' } });
    await within(dialog).findByText('Alpha Only Match');

    // Changing query to Beta must hide Alpha immediately before Beta resolves.
    fireEvent.change(searchInput, { target: { value: 'Beta' } });
    expect(within(dialog).queryByText('Alpha Only Match')).toBeNull();

    await waitFor(() => expect(resolveBeta).toBeTypeOf('function'));
    await act(async () => {
      resolveBeta(jsonResponse({ ok: true, sessions: [], next_page: null }));
    });
    await within(dialog).findByText('No sessions match “Beta”');
  });
});
