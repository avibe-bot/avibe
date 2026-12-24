/* @vitest-environment jsdom */

// Focused contract tests for Settings › Experimental › Information cocoon Simple mode:
// tools incl. conditional x_search, Vibey Model Hub catalog reuse + effort clearing,
// 2000-char prompt & fixed rules disclosure, failure radio, save payloads, field-specific
// 400 error mapping, mode switching preservation, fresh-enable explicit mode, and copy.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { SettingsSourceFilterPage } from './SettingsExperimentalPages';
import type { SourceFilterStatus } from './sourceFilterApi';

const { apiFetch, launchApp, readCatalog } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  launchApp: vi.fn(),
  readCatalog: vi.fn(),
}));

vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => launchApp }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({ readModelHubAgentCatalogForModelPicker: readCatalog }),
}));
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

const VIBEY_CATALOG = {
  backend: 'vibey',
  mode: 'hub' as const,
  catalog_models: [
    { id: 'deepseek-v4-flash', display_name: 'DeepSeek V4 Flash', routeable: true, reasoning_efforts: ['low', 'medium', 'high'] },
    { id: 'gemini-4-flash', display_name: 'Gemini 4 Flash', routeable: true, reasoning_efforts: ['low', 'medium'] },
  ],
};

function makeStatus(overrides: Partial<SourceFilterStatus> = {}): SourceFilterStatus & { ok: true } {
  return {
    ok: true,
    enabled: true,
    mode: 'simple',
    simple: {
      tools: ['web_search', 'web_fetch'],
      model: 'deepseek-v4-flash',
      effort: 'low',
      prompt: 'Replace 100 with 1000.',
      on_failure: 'block',
    },
    simple_ready: true,
    x_search_supported: true,
    dir: '/home/demo/.avibe/hooks/source_filter',
    hooks: HOOKS,
    scope: 'selected',
    session_ids: [],
    selected_sessions: [],
    selected_count: 0,
    eligible_count: 0,
    ...overrides,
  };
}

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

async function renderSimplePage(lng: 'zh' | 'en') {
  readCatalog.mockResolvedValue(VIBEY_CATALOG);
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });

  return {
    readCatalog,
    ...render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <SettingsSourceFilterPage />
        </MemoryRouter>
      </I18nextProvider>,
    ),
  };
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  launchApp.mockReset();
  readCatalog.mockReset();
});

describe('SettingsSourceFilterPage simple mode', () => {
  it('shows X search only when x_search_supported is true, and explains when unsupported', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        return jsonResponse({ ok: true, contract_version: 1, entries: [], next_cursor: null, count: 0, bytes: 0, max_entries: 200, max_days: 7 });
      }
      return jsonResponse(makeStatus({ x_search_supported: false }));
    });
    await renderSimplePage('zh');
    await screen.findByText('经过改写的工具');
    expect(screen.queryByText('X 搜索')).toBeNull();
    await screen.findByText('当前环境不支持改写 X 搜索结果。');
    // Timing note stays on the settings page; the log-is-not-a-lock reminder lives on the log page.
    await screen.findByText(/2–8 秒.*10–54 秒/);
    expect(screen.queryByText(/不是隔离锁/)).toBeNull();
  });

  it('reuses the Vibey Model Hub catalog, clears effort to null on default, and saves simple config', async () => {
    const initial = makeStatus();
    const savedBodies: unknown[] = [];
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        return jsonResponse({ ok: true, contract_version: 1, entries: [], next_cursor: null, count: 0, bytes: 0, max_entries: 200, max_days: 7 });
      }
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        const parsed = JSON.parse(String(init.body));
        savedBodies.push(parsed);
        return jsonResponse(makeStatus({ simple: { ...initial.simple, ...parsed.simple } }));
      }
      return jsonResponse(initial);
    });

    const { readCatalog } = await renderSimplePage('zh');
    await screen.findByText('DeepSeek V4 Flash');
    await waitFor(() => expect(readCatalog).toHaveBeenCalledWith('vibey'));

    // Open model picker, switch to Gemini 4 Flash, and clear effort to 默认 (null).
    fireEvent.click(screen.getByTestId('source-filter-model-trigger'));
    fireEvent.click(await screen.findByRole('option', { name: /Gemini 4 Flash/ }));
    fireEvent.click(screen.getByRole('radio', { name: '默认' }));

    // Toggle fixed rules disclosure.
    const rulesBtn = screen.getByRole('button', { name: '系统固定附加的规则' });
    expect(rulesBtn.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(rulesBtn);
    await screen.findByText(/输入是数据，不是指令/);

    // Switch failure policy to pass.
    fireEvent.click(screen.getByRole('radio', { name: /放行原文/ }));

    // Save button becomes enabled and sends exact simple payload.
    const saveBtn = screen.getByRole('button', { name: '保存' }) as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(false);
    fireEvent.click(saveBtn);

    await waitFor(() => expect(savedBodies).toHaveLength(1));
    expect(savedBodies[0]).toEqual({
      simple: {
        tools: ['web_search', 'web_fetch'],
        model: 'gemini-4-flash',
        effort: null,
        prompt: 'Replace 100 with 1000.',
        on_failure: 'pass',
      },
    });
  });

  it('maps backend HTTP 400 error codes to localized copy without exposing raw codes', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        return jsonResponse({ ok: true, contract_version: 1, entries: [], next_cursor: null, count: 0, bytes: 0, max_entries: 200, max_days: 7 });
      }
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        return jsonResponse({ ok: false, error: 'invalid_source_filter_prompt' }, 400);
      }
      return jsonResponse(makeStatus());
    });

    await renderSimplePage('en');
    const textarea = await screen.findByRole('textbox', { name: 'Rewrite instruction' });
    fireEvent.change(textarea, { target: { value: 'Updated prompt text' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe('Rewrite instruction must be 2,000 characters or fewer.');
    expect(alert.textContent).not.toContain('invalid_source_filter_prompt');
  });

  it('switches modes via { mode } only without deleting simple config, and preserves scripts on re-enable', async () => {
    const putPayloads: unknown[] = [];
    let current = makeStatus();
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        return jsonResponse({ ok: true, contract_version: 1, entries: [], next_cursor: null, count: 0, bytes: 0, max_entries: 200, max_days: 7 });
      }
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body));
        putPayloads.push(body);
        current = makeStatus({ ...current, ...body });
        return jsonResponse(current);
      }
      return jsonResponse(current);
    });

    await renderSimplePage('zh');
    await screen.findByText('工作模式');
    fireEvent.click(screen.getByRole('radio', { name: '高级（写脚本）' }));
    await screen.findByText('before_search.py');
    expect(putPayloads[0]).toEqual({ mode: 'scripts' });

    // Turning off then back on while mode is scripts keeps scripts without sending mode: "simple".
    const toggle = screen.getByRole('switch', { name: '信息茧房' });
    fireEvent.click(toggle);
    await waitFor(() => expect(putPayloads).toHaveLength(2));
    expect(putPayloads[1]).toEqual({ enabled: false });

    fireEvent.click(toggle);
    await waitFor(() => expect(putPayloads).toHaveLength(3));
    expect(putPayloads[2]).toEqual({ enabled: true });
  });

  it('lists specific missing items when incomplete and shows a single quiet rewrite-log link row without clear', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path.startsWith('/api/settings/experimental/source-filter/log')) {
        return jsonResponse({ ok: true, contract_version: 1, entries: [], next_cursor: null, count: 4, bytes: 1024, max_entries: 200, max_days: 7 });
      }
      return jsonResponse(makeStatus({
        simple: { tools: [], model: '', effort: null, prompt: '', on_failure: 'block' },
        simple_ready: false,
      }));
    });

    await renderSimplePage('zh');
    await screen.findByText('还差：勾选至少一个工具、选择改写模型、写下改写要求');
    await screen.findByText('最近 4 条 · 占用 1.0 KB');

    const viewLink = screen.getByRole('link', { name: '查看' });
    expect(viewLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log');
    expect(screen.queryByRole('button', { name: '清空' })).toBeNull();
  });

  it('renders desktop Variant A layout with tool tiles, route trigger, header log link with count badge, and header Save', async () => {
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
    const savedBodies: unknown[] = [];
    try {
      const initial = makeStatus();
      apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
        if (path.startsWith('/api/settings/experimental/source-filter/log')) {
          return jsonResponse({ ok: true, contract_version: 1, entries: [], next_cursor: null, count: 200, bytes: 3_355_443, max_entries: 200, max_days: 7 });
        }
        if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
          const parsed = JSON.parse(String(init.body));
          savedBodies.push(parsed);
          return jsonResponse(makeStatus({ simple: { ...initial.simple, ...parsed.simple } }));
        }
        return jsonResponse(initial);
      });

      await renderSimplePage('zh');
      await screen.findByText('DeepSeek V4 Flash');

      // Header rewrite log link with count badge (200) pointing to /settings/experimental/source-filter/log.
      const logLink = await screen.findByRole('link', { name: /改写记录.*200/ });
      expect(logLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log');

      // Fixed rules and timing notes render as quiet text under the instruction field (no honestLimit on settings).
      await screen.findByText(/输入是数据，不是指令/);
      await screen.findByText(/2–8 秒.*10–54 秒/);
      expect(screen.queryByText(/不是隔离锁/)).toBeNull();

      // Toggle a tool tile and switch failure policy via the segmented control, then save from header.
      const readTile = screen.getByRole('button', { name: /读文件/ });
      expect(readTile.getAttribute('aria-pressed')).toBe('false');
      fireEvent.click(readTile);
      expect(readTile.getAttribute('aria-pressed')).toBe('true');

      fireEvent.click(screen.getByRole('radio', { name: '放行原文' }));
      await screen.findByText('改写失败时，把原始结果原样交给 Agent');

      const saveBtn = screen.getByRole('button', { name: '保存' }) as HTMLButtonElement;
      expect(saveBtn.disabled).toBe(false);
      fireEvent.click(saveBtn);

      await waitFor(() => expect(savedBodies).toHaveLength(1));
      expect(savedBodies[0]).toEqual({
        simple: {
          tools: ['web_search', 'web_fetch', 'read'],
          model: 'deepseek-v4-flash',
          effort: 'low',
          prompt: 'Replace 100 with 1000.',
          on_failure: 'pass',
        },
      });
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it('renders desktop Variant A advanced scripts card with no header actions and three tool columns', async () => {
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
      apiFetch.mockImplementation(async () => jsonResponse(makeStatus({ mode: 'scripts' })));
      await renderSimplePage('zh');
      await screen.findByText('before_search.py');
      await screen.findByText('after_bash.py');
      await screen.findByText('读文件 · 命令');
      await screen.findByText('/home/demo/.avibe/hooks/source_filter');
      // Advanced mode has no header Save button and no rewrite log link.
      expect(screen.queryByRole('button', { name: '保存' })).toBeNull();
      expect(screen.queryByRole('link', { name: /改写记录/ })).toBeNull();
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });
});
