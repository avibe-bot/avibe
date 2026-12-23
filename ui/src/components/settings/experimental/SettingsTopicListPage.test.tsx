/* @vitest-environment jsdom */

// Settings › Experimental › Topics (`experimental.topic-list`): owner-only row
// and detail page, exact zh/en Product copy, serialized quick turns, error
// revert, and switch-off / no-turnover-at-tap guarantees.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { announceExperimentsChanged, EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { capabilitiesFor } from '@/lib/testing/instanceRoleCapabilities';
import { SettingsExperimentalPage } from './SettingsExperimentalPages';
import { SettingsTopicListPage, TOPICS_EXPERIMENT_PATH } from './SettingsTopicListPage';
import { TOPIC_LIST_SETTING_PATH } from './topicListSettingApi';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));

vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
// Isolate both native and fallback clipboard paths at their shared entry point.
vi.mock('@/lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/utils')>(),
  copyTextToClipboard: vi.fn(async () => true),
}));

const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });

type Deferred<T> = { promise: Promise<T>; resolve: (value: T) => void; reject: (err: unknown) => void };
function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function listenExperimentsChanged(): { count: () => number; stop: () => void } {
  let hits = 0;
  const onEvent = () => { hits += 1; };
  window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onEvent);
  return {
    count: () => hits,
    stop: () => window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onEvent),
  };
}

async function renderView(options: {
  lng: 'en' | 'zh';
  role?: InstanceAuthorizationValue['instanceRole'];
  path?: string;
  topicList?: boolean;
}) {
  const { lng, role = 'owner', path = TOPICS_EXPERIMENT_PATH, topicList = false } = options;
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  const auth: InstanceAuthorizationValue = {
    remote: true,
    instanceKind: 'organization',
    instanceRole: role,
    capabilities: role ? capabilitiesFor(role) : DENIED_INSTANCE_CAPABILITIES,
    topicList,
  };
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider value={auth}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/settings/general" element={<div data-testid="general-settings">General</div>} />
            <Route path="/settings/experimental" element={<SettingsExperimentalPage />} />
            <Route path={TOPICS_EXPERIMENT_PATH} element={<SettingsTopicListPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

function mockExperimentalListApis() {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/experimental/source-filter') return answer({ ok: true, enabled: false, dir: '', hooks: {} });
    if (path === '/api/settings/experimental/restore-points') return answer({ enabled: false });
    if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
    if (path === '/api/settings/experimental/voicebox') {
      return answer({ ok: true, installed: false, state_unavailable: false, running: false, paired: false, binding: null, ota_address: null, can_unpair: false, bots: [] });
    }
    if (path === TOPIC_LIST_SETTING_PATH) return answer({ enabled: false });
    return answer({ ok: false, error: 'unexpected' }, 404);
  });
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe.each([
  {
    lng: 'zh' as const,
    title: '话题',
    summary: '实验中：会话和项目合成一个列表。',
    description: '关掉后回到现在的界面，内容都保留。',
    badgeOn: '已开启',
    badgeOff: '关闭',
    saveFailed: '没能保存话题设置，请重试。',
    loadFailed: '读取话题设置失败，请重试。',
  },
  {
    lng: 'en' as const,
    title: 'Topics',
    summary: 'Experimental: sessions and projects in one list.',
    description: "Turning it off brings back today's interface. Everything is kept.",
    badgeOn: 'On',
    badgeOff: 'Off',
    saveFailed: "Couldn't save topics setting. Try again.",
    loadFailed: 'Could not load topics setting. Try again.',
  },
])('Settings › Experimental › Topics ($lng)', ({
  lng, title, summary, description, badgeOn, badgeOff, saveFailed, loadFailed,
}) => {
  it('renders the owner-only row without a switch, with on/off badge and exact copy, and zero extra requests on the list', async () => {
    mockExperimentalListApis();
    await renderView({ lng, role: 'owner', path: '/settings/experimental', topicList: false });

    const row = await screen.findByRole('link', { name: new RegExp(title) });
    expect(row.getAttribute('href')).toBe(TOPICS_EXPERIMENT_PATH);
    expect(within(row).getByText(summary)).toBeTruthy();
    expect(within(row).getByText(badgeOff)).toBeTruthy();
    expect(within(row).queryByRole('switch')).toBeNull();
    // Row reads `/api/session` state via `useTopicListEnabled`; no extra GET on the list.
    expect(apiFetch.mock.calls.some(([path]) => path === TOPIC_LIST_SETTING_PATH)).toBe(false);

    cleanup();
    apiFetch.mockClear();
    mockExperimentalListApis();
    await renderView({ lng, role: 'owner', path: '/settings/experimental', topicList: true });
    const onRow = await screen.findByRole('link', { name: new RegExp(title) });
    expect(within(onRow).getByText(badgeOn)).toBeTruthy();
  });

  it('hides the row and redirects direct URL visits for non-owners without calling the API', async () => {
    mockExperimentalListApis();
    await renderView({ lng, role: 'member', path: '/settings/experimental', topicList: false });
    await screen.findByRole('link', { name: lng === 'zh' ? /信息茧房/ : /Information cocoon/ });
    expect(screen.queryByRole('link', { name: new RegExp(title) })).toBeNull();
    expect(apiFetch.mock.calls.some(([path]) => path === TOPIC_LIST_SETTING_PATH)).toBe(false);

    cleanup();
    apiFetch.mockClear();
    mockExperimentalListApis();
    await renderView({ lng, role: 'viewer', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    await screen.findByTestId('general-settings');
    expect(apiFetch.mock.calls.some(([path]) => path === TOPIC_LIST_SETTING_PATH)).toBe(false);
  });

  it('shows exact copy on the page, waits for the PUT answer before announcing turnover, and reverts with error on failure', async () => {
    const put = deferred<Response>();
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === TOPIC_LIST_SETTING_PATH && !init?.method) return answer({ enabled: false });
      if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') return put.promise;
      return answer({ ok: false }, 404);
    });
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng, role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      await screen.findByRole('heading', { name: title, level: 1 });
      expect(screen.getByText(summary)).toBeTruthy();
      expect(screen.getByText(description)).toBeTruthy();

      const toggle = screen.getByRole('switch', { name: title }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));
      expect(toggle.getAttribute('aria-checked')).toBe('false');

      fireEvent.click(toggle);
      // Switch flips immediately on tap, but list turnover MUST wait for the server answer.
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(0);

      await act(async () => {
        put.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(toggle.getAttribute('aria-checked')).toBe('true');

      // Failed turn-off puts the switch back to true and shows the shipped error.
      apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
        if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') {
          return answer({ ok: false, code: 'unavailable' }, 503);
        }
        return answer({ ok: false }, 404);
      });
      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('false');
      expect((await screen.findByRole('alert')).textContent).toBe(saveFailed);
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(1);
    } finally {
      changed.stop();
    }
  });

  it('keeps the switch disabled and reports load error when initial GET fails', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === TOPIC_LIST_SETTING_PATH) return answer({ ok: false, code: 'unavailable' }, 503);
      return answer({ ok: false }, 404);
    });
    await renderView({ lng, role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    expect((await screen.findByRole('alert')).textContent).toBe(loadFailed);
    const toggle = screen.getByRole('switch', { name: title }) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
  });
});

describe('Settings › Experimental › Topics rapid toggles and live sync', () => {
  it('serializes two quick turns and settles on the last requested value', async () => {
    const firstPut = deferred<Response>();
    const secondPut = deferred<Response>();
    const putBodies: boolean[] = [];

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === TOPIC_LIST_SETTING_PATH && !init?.method) return answer({ enabled: false });
      if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { enabled: boolean };
        putBodies.push(body.enabled);
        return putBodies.length === 1 ? firstPut.promise : secondPut.promise;
      }
      return answer({ ok: false }, 404);
    });

    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      // Two quick turns: ON, then OFF before PUT 1 answers.
      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('false');

      // Only the first PUT is in flight; the second waits so the server never sees them out of order.
      expect(putBodies).toEqual([true]);
      expect(changed.count()).toBe(0);

      await act(async () => {
        firstPut.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(putBodies).toEqual([true, false]));
      expect(changed.count()).toBe(0);
      expect(toggle.getAttribute('aria-checked')).toBe('false');

      await act(async () => {
        secondPut.resolve(answer({ enabled: false }));
      });
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(toggle.getAttribute('aria-checked')).toBe('false');
      expect(screen.queryByRole('alert')).toBeNull();
    } finally {
      changed.stop();
    }
  });

  it('reverts to the first confirmed state when the second of two quick turns fails', async () => {
    const firstPut = deferred<Response>();
    const secondPut = deferred<Response>();
    let putCount = 0;

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === TOPIC_LIST_SETTING_PATH && !init?.method) return answer({ enabled: false });
      if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') {
        putCount += 1;
        return putCount === 1 ? firstPut.promise : secondPut.promise;
      }
      return answer({ ok: false }, 404);
    });

    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      fireEvent.click(toggle);
      await act(async () => {
        firstPut.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(putCount).toBe(2));

      await act(async () => {
        secondPut.resolve(answer({ ok: false, code: 'unavailable' }, 503));
      });
      await screen.findByRole('alert');
      // Server committed PUT 1 (true), PUT 2 failed -> switch reverts to true and app syncs to true.
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(1);
    } finally {
      changed.stop();
    }
  });

  it('coalesces three quick turns (ON -> OFF -> ON) into one PUT when the first already matches', async () => {
    const firstPut = deferred<Response>();
    const putBodies: boolean[] = [];

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === TOPIC_LIST_SETTING_PATH && !init?.method) return answer({ enabled: false });
      if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') {
        putBodies.push((JSON.parse(String(init.body)) as { enabled: boolean }).enabled);
        return firstPut.promise;
      }
      return answer({ ok: false }, 404);
    });

    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      fireEvent.click(toggle);
      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('true');

      await act(async () => {
        firstPut.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(putBodies).toEqual([true]);
      expect(toggle.getAttribute('aria-checked')).toBe('true');
    } finally {
      changed.stop();
    }
  });

  it('re-reads status on an idle Topics page when another window emits experiments.changed', async () => {
    let serverEnabled = false;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === TOPIC_LIST_SETTING_PATH) return answer({ enabled: serverEnabled });
      return answer({ ok: false }, 404);
    });

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Topics' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    serverEnabled = true;
    act(() => {
      announceExperimentsChanged();
    });
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
  });
});
