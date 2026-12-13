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
import { SettingsExperimentalPage, SettingsSourceFilterPage } from './SettingsExperimentalPages';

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
    botRepliesTitle: 'Bots reply while working',
    botRepliesDesc: 'A Bot can answer you while it works, then carry on. Applies to every Bot.',
    botRepliesSaveFailed: "Couldn't save Bots reply while working. Try again.",
    restorePointsTitle: 'Restore points',
    restorePointsDesc: "Experimental: save restore points of a conversation. Context only, not files, working directory, Show Pages, or anything commands did. After you return a conversation to a restore point, an older version of Avibe can open it but can't continue it; upgrade again and it works as before. Nothing is lost.",
    restorePointsSaveFailed: "Couldn't save restore points setting. Try again.",
  },
  {
    lng: 'zh',
    title: '信息茧房',
    use: '启用信息茧房',
    onAll: '已开启 · 所有会话',
    missing: '未找到',
    botRepliesTitle: '伙伴中途回复',
    botRepliesDesc: '伙伴干活时可以先回你一条，再接着做。对所有伙伴生效。',
    botRepliesSaveFailed: '没能保存伙伴中途回复设置，请重试。',
    restorePointsTitle: '存档点',
    restorePointsDesc: '实验中：给对话保存存档点。只保存对话上下文，不包括文件、工作目录、Show Page 和命令做过的事。对话回到存档点后，旧版 Avibe 仍能打开它，但无法继续对话；再次升级后就能照常使用，内容不会丢失。',
    restorePointsSaveFailed: '没能保存存档点设置，请重试。',
  },
])('Settings › Experimental ($lng)', ({ lng, title, use, onAll, missing, botRepliesTitle, botRepliesDesc, botRepliesSaveFailed, restorePointsTitle, restorePointsDesc, restorePointsSaveFailed }) => {
  it('lists Information cocoon without a switch in its row and shows the global Bots reply while working switch (default off, persists PUT)', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') return answer(status(true));
      if (path === '/api/settings/experimental/bot-replies' && !init?.method) return answer({ enabled: false });
      if (path === '/api/settings/experimental/bot-replies' && init?.method === 'PUT') {
        return answer(JSON.parse(String(init.body)));
      }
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
    await page(lng);
    const row = await screen.findByRole('link', { name: new RegExp(title) });
    expect(row.getAttribute('href')).toBe('/settings/experimental/source-filter');
    await screen.findByText(onAll);
    expect(within(row).queryByRole('switch')).toBeNull();

    await screen.findByText(botRepliesTitle);
    await screen.findByText(botRepliesDesc);
    const toggle = screen.getByRole('switch', { name: botRepliesTitle }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
    expect(apiFetch).toHaveBeenCalledWith(
      '/api/settings/experimental/bot-replies',
      expect.objectContaining({ method: 'PUT', body: JSON.stringify({ enabled: true }) }),
    );

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'));
    expect(apiFetch).toHaveBeenLastCalledWith(
      '/api/settings/experimental/bot-replies',
      expect.objectContaining({ method: 'PUT', body: JSON.stringify({ enabled: false }) }),
    );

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

  it('keeps Bots reply while working off and reports an error when saving fails', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') return answer(status(false));
      if (path === '/api/settings/experimental/bot-replies' && !init?.method) return answer({ enabled: false });
      if (path === '/api/settings/experimental/bot-replies' && init?.method === 'PUT') {
        return answer({ error: 'failed' }, 500);
      }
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
    const toggle = screen.getByRole('switch', { name: botRepliesTitle }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    fireEvent.click(toggle);
    expect((await screen.findByRole('alert')).textContent).toBe(botRepliesSaveFailed);
    expect(toggle.getAttribute('aria-checked')).toBe('false');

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
