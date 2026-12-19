/* @vitest-environment jsdom */

// Settings › Experimental (ui/design: settings/source-filter/*): the renamed experiment
// keeps its existing route, API and hook directory. Real catalogs guard the displayed name;
// the former key-only translation stub could not catch a stale name in either language.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { Profiler, type ProfilerOnRenderCallback } from 'react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '@/context/InstanceAuthorizationContext';
import { capabilitiesFor } from '@/lib/testing/instanceRoleCapabilities';
import { HookRow, SettingsExperimentalPage, SettingsSourceFilterPage } from './SettingsExperimentalPages';
import { sourceFilterApi, type SourceFilterHook } from './sourceFilterApi';

const { apiFetch, launchApp } = vi.hoisted(() => ({ apiFetch: vi.fn(), launchApp: vi.fn() }));

vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => launchApp }));

vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
// Isolate both native and fallback clipboard paths at their shared entry point.
vi.mock('@/lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/utils')>(),
  copyTextToClipboard: vi.fn(async () => true),
}));

const hook = (found: boolean) => ({ found, last_failure: null });
const status = (enabled: boolean) => ({
  ok: true,
  enabled,
  dir: '/home/demo/.avibe/hooks/source_filter',
  hooks: {
    before_search: hook(true), after_search: hook(false), before_fetch: hook(false), after_fetch: hook(false),
    after_read: hook(false), after_bash: hook(false),
  },
});
const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });

const OWNER_AUTH: InstanceAuthorizationValue = {
  remote: false,
  instanceKind: 'personal',
  instanceRole: 'owner',
  capabilities: capabilitiesFor('owner'),
};

async function page(lng: string, detail = false, onCommit: ProfilerOnRenderCallback = () => {}) {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider value={OWNER_AUTH}>
        <MemoryRouter>
          <Profiler id="experimental" onRender={onCommit}>
            {detail ? <SettingsSourceFilterPage /> : <SettingsExperimentalPage />}
          </Profiler>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  launchApp.mockReset();
});

describe.each([
  {
    lng: 'en',
    title: 'Information cocoon',
    use: 'Use information cocoon',
    onAll: 'On · All sessions',
    missing: 'Not Found',
    restorePointsTitle: 'Restore points',
    restorePointsDesc: "Experimental: save restore points of a conversation. Context only, not files, working directory, Show Pages, or anything commands did. A conversation returned to a restore point can't continue on an older Avibe; upgrade again and it works. Nothing is lost.",
    restorePointsSaveFailed: "Couldn't save restore points setting. Try again.",
  },
  {
    lng: 'zh',
    title: '信息茧房',
    use: '启用信息茧房',
    onAll: '已开启 · 所有会话',
    missing: '未找到',
    restorePointsTitle: '存档点',
    restorePointsDesc: '实验中：给对话保存存档点。只保存对话上下文，不包括文件、工作目录、Show Page 和命令做过的事。回到过存档点的对话在旧版 Avibe 里不能继续，升级后恢复，内容不丢。',
    restorePointsSaveFailed: '没能保存存档点设置，请重试。',
  },
])('Settings › Experimental ($lng)', ({ lng, title, use, onAll, missing, restorePointsTitle, restorePointsDesc, restorePointsSaveFailed }) => {
  it('lists Information cocoon without a switch in its row, omits the retired bot-replies switch, and persists Restore points', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') return answer(status(true));
      if (path === '/api/settings/experimental/restore-points' && !init?.method) return answer({ enabled: false });
      if (path === '/api/settings/experimental/restore-points' && init?.method === 'PUT') {
        return answer(JSON.parse(String(init.body)));
      }
      if (path === '/api/settings/experimental/context-rewrite' && !init?.method) return answer({ enabled: false });
      if (path === '/api/settings/experimental/context-rewrite' && init?.method === 'PUT') {
        return answer(JSON.parse(String(init.body)));
      }
      if (path === '/api/settings/experimental/voicebox') {
        return answer({ ok: true, installed: false, state_unavailable: false, running: false, paired: false, binding: null, ota_address: null, can_unpair: false, bots: [] });
      }
      return answer({ error: 'unexpected' }, 404);
    });
    const { container } = await page(lng);
    const row = await screen.findByRole('link', { name: new RegExp(title) });
    expect(row.getAttribute('href')).toBe('/settings/experimental/source-filter');
    const badge = await screen.findByText(onAll);
    expect(within(row).getAllByText(onAll)).toEqual([badge]);
    const copy = (lng === 'zh' ? zh : en).settings.experimental.sourceFilter;
    expect(screen.getByRole('link', { name: `${title}${onAll}${copy.summary}`, exact: true })).toBe(row);
    expect(within(row).queryByRole('switch')).toBeNull();
    expect(container.querySelector('[data-experiment="bot-replies"]')).toBeNull();
    expect(apiFetch.mock.calls.some(([path]) => path === '/api/settings/experimental/bot-replies')).toBe(false);

    // Owner-only Restore points switch: default off, ONE plain scope sentence, persists PUT.
    await screen.findByText(restorePointsTitle);
    await screen.findByText(restorePointsDesc);
    const restoreToggle = screen.getByRole('switch', { name: restorePointsTitle }) as HTMLButtonElement;
    await waitFor(() => expect(restoreToggle.disabled).toBe(false));
    expect(restoreToggle.getAttribute('aria-checked')).toBe('false');

    fireEvent.click(restoreToggle);
    await waitFor(() => expect(restoreToggle.getAttribute('aria-checked')).toBe('true'));
    expect(apiFetch).toHaveBeenCalledWith(
      '/api/settings/experimental/restore-points',
      expect.objectContaining({ method: 'PUT', body: JSON.stringify({ enabled: true }) }),
    );
  });

  it('keeps Restore points off and reports an error when saving fails', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') return answer(status(false));
      if (path === '/api/settings/experimental/restore-points' && !init?.method) return answer({ enabled: false });
      if (path === '/api/settings/experimental/restore-points' && init?.method === 'PUT') {
        return answer({ ok: false, code: 'unavailable' }, 503);
      }
      if (path === '/api/settings/experimental/context-rewrite' && !init?.method) return answer({ enabled: false });
      if (path === '/api/settings/experimental/context-rewrite' && init?.method === 'PUT') {
        return answer({ ok: false, code: 'unavailable' }, 503);
      }
      if (path === '/api/settings/experimental/voicebox') {
        return answer({ ok: true, installed: false, state_unavailable: false, running: false, paired: false, binding: null, ota_address: null, can_unpair: false, bots: [] });
      }
      return answer({ error: 'unexpected' }, 404);
    });
    await page(lng);
    const restoreToggle = screen.getByRole('switch', { name: restorePointsTitle }) as HTMLButtonElement;
    await waitFor(() => expect(restoreToggle.disabled).toBe(false));
    fireEvent.click(restoreToggle);
    await screen.findByText(restorePointsSaveFailed);
    expect(restoreToggle.getAttribute('aria-checked')).toBe('false');
  });

  it('uses the new title and switch label while keeping the API and script directory', async () => {
    let putCount = 0;
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        putCount += 1;
        return answer(status(true));
      }
      return answer(status(false));
    });
    await page(lng, true);
    await screen.findByRole('heading', { name: title });
    await screen.findByText(use);
    // Owner-facing trade-off stays visible before enabling, and is mode-neutral.
    const note = await screen.findByText(lng === 'en' ? /applicable Vibey sessions use Avibe's search tools/ : /适用的会话改用 Avibe 的搜索工具/);
    expect(note.textContent).toContain(lng === 'en' ? 'Simple mode' : '简单模式');
    expect(note.textContent).toContain(lng === 'en' ? 'slows those sessions down' : '会让这些会话变慢');
    expect(note.textContent).toContain(lng === 'en' ? 'turn it on only where you need it' : '建议只在需要的会话里开启');
    expect(screen.queryByRole('link', { name: lng === 'en' ? 'How to write scripts' : '脚本怎么写' })).toBeNull();
    const toggle = await screen.findByRole('switch');
    await waitFor(() => expect((toggle as HTMLButtonElement).disabled).toBe(false));
    expect(screen.queryByText('before_search.py')).toBeNull();
    fireEvent.click(toggle);
    await screen.findByText('before_search.py');
    await screen.findByRole('link', { name: lng === 'en' ? 'How to write scripts' : '脚本怎么写' });
    expect(note.isConnected).toBe(true);
    await screen.findByText('/home/demo/.avibe/hooks/source_filter');
    expect(putCount).toBe(1);
    const putCall = apiFetch.mock.calls.find(([p, i]) => p === '/api/settings/experimental/source-filter' && (i as RequestInit | undefined)?.method === 'PUT');
    expect(putCall?.[1]).toMatchObject({ method: 'PUT', body: JSON.stringify({ enabled: true, mode: 'simple' }) });
    await screen.findByText('after_read.py');
    await screen.findByText('after_bash.py');
    expect(screen.queryByText('before_read.py')).toBeNull();
    expect(screen.queryByText('before_bash.py')).toBeNull();
    expect(screen.getAllByText(missing)).toHaveLength(5);
  });

  // The settings boundary owns target construction and non-mutating navigation. Launcher tests
  // cover platform dispatch; this catches a missing/failed row becoming disabled or using HOME.
  it('opens all six script names, including missing and failed hooks, without changing files or the switch', async () => {
    const current = status(true);
    const failed = { found: true, last_failure: { at: '2026-11-28T12:00:00Z', reason: 'fixture failure' } };
    const names = ['before_search', 'after_search', 'before_fetch', 'after_fetch', 'after_read', 'after_bash'];
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      if (path === '/api/settings/experimental/source-filter') {
        return answer({ ...current, hooks: { ...current.hooks, after_bash: failed } });
      }
      const filename = new URL(path, 'http://fixture').searchParams.get('path')!.split('/').pop();
      return filename === 'before_search.py' || filename === 'after_bash.py'
        ? answer({ ok: true, mtime: 42 })
        : answer({ ok: false, error: { code: 'not_found' } }, 404);
    });
    await page(lng, true);
    for (const [index, name] of names.entries()) {
      fireEvent.click(await screen.findByRole('button', { name: `${name}.py`, exact: true }));
      await waitFor(() => expect(launchApp).toHaveBeenCalledTimes(index + 1));
      expect(launchApp).toHaveBeenLastCalledWith({
        appId: 'editor', title: `${name}.py`,
        params: {
          path: `/home/demo/.avibe/hooks/source_filter/${name}.py`, filename: `${name}.py`,
          rootDir: '/home/demo/.avibe/hooks/source_filter', mtime: index === 0 || index === 5 ? 42 : null,
        },
      });
    }
    const nonContextCalls = apiFetch.mock.calls.filter(([path]) => path !== '/api/settings/experimental/context-rewrite');
    expect(nonContextCalls).toHaveLength(7);
    expect(apiFetch.mock.calls.every(([path, init]) =>
      !init?.method && (
        path === '/api/settings/experimental/source-filter'
        || path === '/api/settings/experimental/context-rewrite'
        || path.startsWith('/api/files/meta?')
      ),
    )).toBe(true);
  });

  it.each(['success', 'permission_denied'] as const)('keeps an immediate script click when the loaded panel commits (%s)', async (outcome) => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      if (path === '/api/settings/experimental/source-filter') return answer(status(true));
      return outcome === 'success'
        ? answer({ ok: true, mtime: 42 })
        : answer({ ok: false, error: { code: 'permission_denied', message: 'raw failure' } }, 403);
    });
    let clicked = false;
    await page(lng, true, () => {
      const button = screen.queryByRole('button', { name: 'before_search.py', exact: true });
      if (!button || clicked) return;
      clicked = true;
      // A committed panel can receive a click before its passive effects run. Profiler makes
      // that ordering deterministic without sleeps, runner load, or a longer findBy timeout.
      button.click();
    });
    await waitFor(() => expect(clicked).toBe(true));
    const nonContextCalls = apiFetch.mock.calls.filter(([path]) => path !== '/api/settings/experimental/context-rewrite');
    expect(nonContextCalls).toHaveLength(2);
    if (outcome === 'success') {
      await waitFor(() => expect(launchApp).toHaveBeenCalledOnce());
      expect(launchApp).toHaveBeenCalledWith({
        appId: 'editor', title: 'before_search.py', params: {
          path: '/home/demo/.avibe/hooks/source_filter/before_search.py', filename: 'before_search.py',
          rootDir: '/home/demo/.avibe/hooks/source_filter', mtime: 42,
        },
      });
    } else {
      expect((await screen.findByRole('alert')).textContent).toBe((lng === 'en' ? en : zh).apps.fileBrowser.errors.permission_denied);
      expect(launchApp).not.toHaveBeenCalled();
    }
  });

  it.each(['success', 'permission_denied'] as const)('ignores a pending metadata result after disabling the panel (%s)', async (outcome) => {
    let finish!: (response: Response) => void;
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') return answer(status(false));
      if (path === '/api/settings/experimental/source-filter') return answer(status(true));
      return new Promise<Response>(resolve => { finish = resolve; });
    });
    await page(lng, true);
    fireEvent.click(await screen.findByRole('button', { name: 'before_search.py', exact: true }));
    fireEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(screen.queryByText('before_search.py')).toBeNull());
    await act(async () => finish(outcome === 'success'
      ? answer({ ok: true, mtime: 42 })
      : answer({ ok: false, error: { code: 'permission_denied', message: 'raw failure' } }, 403)));
    expect(launchApp).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('reports a metadata failure instead of silently opening without save-conflict protection', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      if (path === '/api/settings/experimental/source-filter') return answer(status(true));
      return answer({ ok: false, error: { code: 'permission_denied', message: 'raw failure' } }, 403);
    });
    await page(lng, true);
    fireEvent.click(await screen.findByRole('button', { name: 'before_search.py', exact: true }));
    expect((await screen.findByRole('alert')).textContent).toBe((lng === 'en' ? en : zh).apps.fileBrowser.errors.permission_denied);
    expect(launchApp).not.toHaveBeenCalled();
  });
});

it.each([
  ['/custom/中文 hooks/source_filter/', '/custom/中文 hooks/source_filter/after_read.py'],
  ['C:\\Users\\demo\\.avibe\\hooks\\source_filter', 'C:\\Users\\demo\\.avibe\\hooks\\source_filter\\after_read.py'],
  ['\\\\server\\share\\hooks', '\\\\server\\share\\hooks\\after_read.py'],
])('uses the API directory for %s', async (dir, path) => {
  apiFetch.mockImplementation(async (reqPath: string) => {
    if (reqPath === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
    if (reqPath === '/api/settings/experimental/source-filter') return answer({ ...status(true), dir });
    return answer({ ok: true, mtime: 9 });
  });
  await page('en', true);
  fireEvent.click(await screen.findByRole('button', { name: 'after_read.py', exact: true }));
  await waitFor(() => expect(launchApp).toHaveBeenCalledWith({
    appId: 'editor', title: 'after_read.py', params: { path, filename: 'after_read.py', rootDir: dir, mtime: 9 },
  }));
  expect(apiFetch).toHaveBeenCalledWith(`/api/files/meta?path=${encodeURIComponent(path)}`);
});

it('ignores an older click and a metadata read finishing after the page closes', async () => {
  let finishFirst!: (response: Response) => void;
  let finishLast!: (response: Response) => void;
  let metaCalls = 0;
  apiFetch.mockImplementation(async (reqPath: string) => {
    if (reqPath === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
    if (reqPath === '/api/settings/experimental/source-filter') return answer(status(true));
    metaCalls += 1;
    if (metaCalls === 1) return new Promise<Response>(resolve => { finishFirst = resolve; });
    if (metaCalls === 2) return answer({ ok: true, mtime: 2 });
    return new Promise<Response>(resolve => { finishLast = resolve; });
  });
  const view = await page('en', true);
  fireEvent.click(await screen.findByRole('button', { name: 'before_search.py', exact: true }));
  fireEvent.click(screen.getByRole('button', { name: 'after_read.py', exact: true }));
  await waitFor(() => expect(launchApp).toHaveBeenCalledOnce());
  expect(launchApp.mock.calls[0][0].params.filename).toBe('after_read.py');
  await act(async () => finishFirst(answer({ ok: true, mtime: 1 })));
  expect(launchApp).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: 'after_bash.py', exact: true }));
  view.unmount();
  await act(async () => finishLast(answer({ ok: true, mtime: 3 })));
  expect(launchApp).toHaveBeenCalledOnce();
});

it('loads persisted context-rewrite flag directly on the source-filter page after reload', async () => {
  apiFetch.mockImplementation(async (reqPath: string) => {
    if (reqPath === '/api/settings/experimental/context-rewrite') return answer({ enabled: true });
    if (reqPath === '/api/settings/experimental/source-filter') return answer(status(true));
    return answer({ ok: false }, 404);
  });
  await page('zh', true);
  const link = await screen.findByRole('link', { name: /改写会话上下文/ });
  expect(link.getAttribute('href')).toBe('/settings/experimental/source-filter/context');
});

async function renderHookRow(lng: 'en' | 'zh', hookData: SourceFilterHook, file = 'after_fetch.py') {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
  return render(
    <I18nextProvider i18n={i18n}>
      <HookRow file={file} hook={hookData} onOpen={() => {}} />
    </I18nextProvider>,
  );
}

describe.each([
  {
    lng: 'en' as const,
    foundBadge: 'Found',
    lastFailedBadge: 'Last run failed',
    prefix: 'Latest block ',
    colon: ': ',
    failureSuffix: 'that call was blocked',
  },
  {
    lng: 'zh' as const,
    foundBadge: '已找到',
    lastFailedBadge: '上次运行失败',
    prefix: '最近一次拦下 ',
    colon: '：',
    failureSuffix: '那次调用已拦下',
  },
])('HookRow latest block line ($lng)', ({ lng, foundBadge, lastFailedBadge, prefix, colon, failureSuffix }) => {
  it('renders latest block with reason wrapped up to 3 lines with full text in title, without turning the card red', async () => {
    const reason = 'blocked domain policy violation for external research query';
    const { container } = await renderHookRow(lng, {
      found: true,
      last_failure: null,
      last_block: { tool: 'web_fetch', at: '2026-12-16T10:15:00Z', reason },
    });

    const row = container.querySelector('[data-hook="after_fetch.py"]')!;
    expect(row.className).not.toContain('bg-destructive');
    expect(within(row as HTMLElement).getByText(foundBadge)).toBeTruthy();
    expect(within(row as HTMLElement).queryByText(lastFailedBadge)).toBeNull();

    const line = container.querySelector('[data-hook="after_fetch.py"] > span.text-muted') as HTMLSpanElement | null;
    expect(line).not.toBeNull();
    expect(line!.textContent).toMatch(new RegExp(`^${prefix}.+ · web_fetch${colon}${reason}$`));
    expect(line!.textContent).not.toContain('2026-12-16T10:15:00Z');
    expect(line!.getAttribute('title')).toBe(line!.textContent);
    expect(line!.className).toContain('line-clamp-3');
    expect(line!.className).toContain('break-words');
    expect(line!.className).not.toContain('truncate');
    expect(line!.className).toContain('text-[11.5px]');
  });

  it.each(['', '   '])('renders latest block without reason when reason is %j', async (emptyReason) => {
    const { container } = await renderHookRow(lng, {
      found: true,
      last_failure: null,
      last_block: { tool: 'bash', at: '2026-12-16T10:15:00Z', reason: emptyReason },
    }, 'after_bash.py');

    const row = container.querySelector('[data-hook="after_bash.py"]')!;
    expect(row.className).not.toContain('bg-destructive');
    const line = container.querySelector('[data-hook="after_bash.py"] > span.text-muted') as HTMLSpanElement | null;
    expect(line).not.toBeNull();
    expect(line!.textContent).toMatch(new RegExp(`^${prefix}.+ · bash$`));
    expect(line!.textContent).not.toContain(colon);
    expect(line!.getAttribute('title')).toBe(line!.textContent);
  });

  it('renders no block line when last_block is null or script is not found', async () => {
    const first = await renderHookRow(lng, { found: true, last_failure: null, last_block: null });
    expect(first.container.querySelector('[data-hook="after_fetch.py"] > span.text-muted')).toBeNull();
    expect(screen.queryByText(new RegExp(prefix))).toBeNull();
    first.unmount();

    const second = await renderHookRow(lng, {
      found: false,
      last_failure: null,
      last_block: { tool: 'web_fetch', at: '2026-12-16T10:15:00Z', reason: 'stale' },
    });
    expect(second.container.querySelector('[data-hook="after_fetch.py"] > span.text-muted')).toBeNull();
    expect(screen.queryByText(new RegExp(prefix))).toBeNull();
  });

  it('renders both failure and latest block lines in order (failure first) when both exist', async () => {
    const { container } = await renderHookRow(lng, {
      found: true,
      last_failure: { at: '2026-12-16T09:00:00Z', reason: 'timed out after 600 s' },
      last_block: { tool: 'web_fetch', at: '2026-12-16T08:30:00Z', reason: 'blocked internal host' },
    });

    const row = container.querySelector('[data-hook="after_fetch.py"]')!;
    expect(row.className).toContain('bg-destructive');
    expect(within(row as HTMLElement).getByText(lastFailedBadge)).toBeTruthy();

    const mutedLines = Array.from(row.querySelectorAll(':scope > span.text-muted'));
    expect(mutedLines).toHaveLength(2);
    expect(mutedLines[0].textContent).toContain(failureSuffix);
    expect(mutedLines[0].getAttribute('title')).toBe('timed out after 600 s');
    expect(mutedLines[1].textContent).toMatch(new RegExp(`^${prefix}.+ · web_fetch${colon}blocked internal host$`));
    expect(mutedLines[1].getAttribute('title')).toBe(mutedLines[1].textContent);
  });
});

it('normalizes missing last_block to null and preserves valid last_block payloads in sourceFilterApi.get()', async () => {
  apiFetch.mockResolvedValueOnce(answer({
    ok: true,
    enabled: true,
    mode: 'scripts',
    dir: '/home/demo/.avibe/hooks/source_filter',
    hooks: {
      before_search: { found: true, last_failure: null },
      after_search: {
        found: true,
        last_failure: null,
        last_block: { tool: 'web_search', at: '2026-12-16T10:15:00Z', reason: 'restricted query' },
      },
      before_fetch: {
        found: true,
        last_failure: null,
        last_block: { tool: 'web_fetch', at: '2026-12-16T10:10:00Z', reason: '' },
      },
      after_fetch: { found: false, last_failure: null, last_block: null },
      after_read: { found: true, last_failure: null, last_block: { tool: '', at: '2026-12-16T10:00:00Z', reason: 'invalid' } },
      after_bash: { found: false, last_failure: null },
    },
  }));

  const normalized = await sourceFilterApi.get();
  expect(normalized.hooks.before_search.last_block).toBeNull();
  expect(normalized.hooks.after_search.last_block).toEqual({
    tool: 'web_search',
    at: '2026-12-16T10:15:00Z',
    reason: 'restricted query',
  });
  expect(normalized.hooks.before_fetch.last_block).toEqual({
    tool: 'web_fetch',
    at: '2026-12-16T10:10:00Z',
    reason: '',
  });
  expect(normalized.hooks.after_fetch.last_block).toBeNull();
  expect(normalized.hooks.after_read.last_block).toBeNull();
  expect(normalized.hooks.after_bash.last_block).toBeNull();
});

it('confirms before enabling full desktop control and explains all-display screenshots', async () => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/experimental/computer-use-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/experimental/computer-use-desktop' && init?.method === 'PUT') {
      return answer({ supported: true, available: true, enabled: true });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect(screen.getByText(/see all your displays/)).toBeTruthy();
  expect(screen.getByText(/Full desktop control does not support dragging/)).toBeTruthy();

  fireEvent.click(toggle);
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByRole('heading', { name: 'Allow Agent to control the entire desktop?' })).toBeTruthy();
  expect(within(dialog).getByText(/Full desktop control does not support dragging/)).toBeTruthy();
  expect(apiFetch.mock.calls.some(([path, init]) =>
    path === '/api/settings/experimental/computer-use-desktop' && (init as RequestInit | undefined)?.method === 'PUT',
  )).toBe(false);

  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));
  await waitFor(() => expect(apiFetch).toHaveBeenCalledWith(
    '/api/settings/experimental/computer-use-desktop',
    expect.objectContaining({ method: 'PUT', body: JSON.stringify({ enabled: true }) }),
  ));
});

it('keeps the desktop row visible and explains local-only access on a remote request', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/experimental/computer-use-desktop') {
      return answer({ error: 'direct_loopback_required' }, 403);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  const localOnly = await screen.findByText(/This can only be turned on in Avibe on this Mac/);
  const row = localOnly.closest('[data-experiment="computer-use-desktop"]') as HTMLElement;
  expect(row).toBeTruthy();
  expect((within(row).getByRole('switch') as HTMLButtonElement).disabled).toBe(true);
});

it('shows a load failure when the desktop setting cannot be read', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/experimental/computer-use-desktop') return answer({}, 500);
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  expect(await screen.findByText(/Could not read the desktop control setting/)).toBeTruthy();
});

it('shows an enable failure inside the confirmation dialog', async () => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/experimental/computer-use-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/experimental/computer-use-desktop' && init?.method === 'PUT') {
      return answer({ ok: false, code: 'desktop_control_unavailable', reason: 'screen_recording' }, 409);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  fireEvent.click(await screen.findByRole('switch', { name: 'Allow full desktop control' }));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));

  await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toContain(
    'Screen Recording permission is missing.',
  ));
  expect(screen.getAllByText(/Screen Recording permission is missing/)).toHaveLength(1);
  expect((within(dialog).getByRole('button', { name: 'Enable' }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole('dialog')).toBeTruthy();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' }) as HTMLButtonElement;
  expect(toggle.disabled).toBe(true);
  const row = toggle.closest('[data-experiment="computer-use-desktop"]') as HTMLElement;
  expect(within(row).getByRole('status').textContent).toContain(
    'Screen Recording permission is missing.',
  );
});

it('shows a rejected desktop control request once and clears it on reopen', async () => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/experimental/computer-use-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/experimental/computer-use-desktop' && init?.method === 'PUT') {
      return answer({ ok: false, code: 'invalid_payload' }, 400);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  fireEvent.click(await screen.findByRole('switch', { name: 'Allow full desktop control' }));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));

  await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toContain(
    'The full desktop control request was invalid.',
  ));
  expect(screen.getAllByText(/The full desktop control request was invalid/)).toHaveLength(1);
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect(screen.queryByText(/The full desktop control request was invalid/)).toBeNull();
  fireEvent.click(toggle);
  expect(within(await screen.findByRole('dialog')).queryByRole('alert')).toBeNull();
  expect(apiFetch.mock.calls.filter(([path, init]) =>
    path === '/api/settings/experimental/computer-use-desktop' && (init as RequestInit | undefined)?.method === 'PUT',
  )).toHaveLength(1);
});

it.each([
  ['direct_loopback_required', 'This can only be turned on in Avibe on this Mac.'],
  ['instance_access_forbidden', 'Only the instance owner can change full desktop control.'],
])('explains the server refusal %s in the confirmation dialog', async (error, message) => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/experimental/computer-use-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/experimental/computer-use-desktop' && init?.method === 'PUT') {
      return answer({ ok: false, error }, 403);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  fireEvent.click(await screen.findByRole('switch', { name: 'Allow full desktop control' }));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));

  await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toContain(message));
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  expect((await screen.findByRole('switch', { name: 'Allow full desktop control' }) as HTMLButtonElement).disabled).toBe(true);
});

it('keeps an enabled switch visible and explains missing screen recording permission', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/experimental/computer-use-desktop') {
      return answer({
        supported: true,
        available: false,
        enabled: true,
        reason: 'screen_recording',
      });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect(toggle.getAttribute('aria-checked')).toBe('true');
  expect((toggle as HTMLButtonElement).disabled).toBe(false);
  expect(screen.getByText(/Screen Recording permission is missing/)).toBeTruthy();
});

it('shows Avibe Desktop runtime unavailability and prevents enabling it', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/experimental/computer-use-desktop') {
      return answer({
        supported: true,
        available: false,
        enabled: false,
        reason: 'desktop_runtime_unavailable',
      });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect((toggle as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText(/Avibe Desktop is not running/)).toBeTruthy();
});

it('explains when the saved desktop setting cannot be verified', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/experimental/computer-use-desktop') {
      return answer({
        supported: true,
        available: true,
        enabled: null,
      });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect((toggle as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText(/could not verify the Computer Use state/)).toBeTruthy();
});
