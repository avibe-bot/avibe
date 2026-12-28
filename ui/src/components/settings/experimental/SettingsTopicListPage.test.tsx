/* @vitest-environment jsdom */

// Settings › Experimental › Topics (`experimental.topic-list`): owner-only row
// and detail page, exact zh/en Product copy, serialized quick turns, post-loop
// server-truth reconciliation, 30 s PUT timeout + busy state, load-error retry
// + foreground re-read, session-flag fallback, cache:'no-store' GETs, and
// 503 unavailable recovery.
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
import { TOPIC_LIST_PUT_TIMEOUT_MS, TOPIC_LIST_SETTING_PATH } from './topicListSettingApi';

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

/** Single-truth stand-in server: PUT mutates `enabled` and GET always returns it. */
function createTopicSettingServer(initial = false) {
  let enabled = initial;
  const putBodies: boolean[] = [];
  const getInits: Array<RequestInit | undefined> = [];
  let onGet: ((init?: RequestInit) => Promise<Response> | Response) | null = null;
  let onPut: ((next: boolean, init?: RequestInit) => Promise<Response> | Response) | null = null;

  const install = () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter') return answer({ ok: true, enabled: false, dir: '', hooks: {} });
      if (path === '/api/settings/experimental/restore-points') return answer({ enabled: false });
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      if (path === '/api/settings/experimental/voicebox') {
        return answer({ ok: true, installed: false, state_unavailable: false, running: false, paired: false, binding: null, ota_address: null, can_unpair: false, bots: [] });
      }
      if (path === TOPIC_LIST_SETTING_PATH && (!init?.method || init.method === 'GET')) {
        getInits.push(init);
        if (onGet) return onGet(init);
        return answer({ enabled });
      }
      if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { enabled: boolean };
        putBodies.push(body.enabled);
        if (onPut) return onPut(body.enabled, init);
        enabled = body.enabled;
        return answer({ enabled });
      }
      return answer({ ok: false, error: 'unexpected' }, 404);
    });
  };

  return {
    install,
    get enabled() { return enabled; },
    set enabled(value: boolean) { enabled = value; },
    putBodies,
    getInits,
    setOnGet(fn: ((init?: RequestInit) => Promise<Response> | Response) | null) { onGet = fn; },
    setOnPut(fn: ((next: boolean, init?: RequestInit) => Promise<Response> | Response) | null) { onPut = fn; },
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
  const makeTree = (currentTopicList: boolean) => {
    const auth: InstanceAuthorizationValue = {
      remote: true,
      instanceKind: 'organization',
      instanceRole: role,
      capabilities: role ? capabilitiesFor(role) : DENIED_INSTANCE_CAPABILITIES,
      topicList: currentTopicList,
    };
    return (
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
      </I18nextProvider>
    );
  };
  const view = render(makeTree(topicList));
  return {
    ...view,
    setSessionTopicList: (next: boolean) => view.rerender(makeTree(next)),
  };
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe.each([
  {
    lng: 'zh' as const,
    title: '话题',
    use: '启用话题',
    summary: '实验中：会话和项目合成一个列表。你还没回复时，伙伴可以改写它的上一条消息，不再另发一条。',
    description: '关掉后回到原来的界面，内容都保留。',
    badgeOn: '已开启',
    badgeOff: '关闭',
    saveFailed: '没能保存话题设置，请重试。',
    loadFailed: '没能读取话题设置。',
    retryLabel: '重试',
  },
  {
    lng: 'en' as const,
    title: 'Topics',
    use: 'Use Topics',
    summary: 'Experimental: sessions and projects in one list. Until you reply, a Bot can rewrite its last message instead of sending another.',
    description: 'Turning it off brings back the previous interface. Everything is kept.',
    badgeOn: 'On',
    badgeOff: 'Off',
    saveFailed: "Couldn't save the Topics setting. Try again.",
    loadFailed: "Couldn't load the Topics setting.",
    retryLabel: 'Retry',
  },
])('Settings › Experimental › Topics ($lng)', ({
  lng, title, use, summary, description, badgeOn, badgeOff, saveFailed, loadFailed, retryLabel,
}) => {
  it('renders the owner-only row without a switch, with on/off badge and exact copy, and zero extra requests on the list', async () => {
    const server = createTopicSettingServer(false);
    server.install();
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
    server.install();
    await renderView({ lng, role: 'owner', path: '/settings/experimental', topicList: true });
    const onRow = await screen.findByRole('link', { name: new RegExp(title) });
    expect(within(onRow).getByText(badgeOn)).toBeTruthy();
  });

  it('shows the row to a Member, and hides it and redirects direct URL visits for Viewers without calling the API', async () => {
    const server = createTopicSettingServer(false);
    server.install();
    await renderView({ lng, role: 'member', path: '/settings/experimental', topicList: false });
    await screen.findByRole('link', { name: lng === 'zh' ? /信息茧房/ : /Information cocoon/ });
    expect(screen.getByRole('link', { name: new RegExp(title) })).toBeTruthy();

    cleanup();
    apiFetch.mockClear();
    server.install();
    await renderView({ lng, role: 'viewer', path: '/settings/experimental', topicList: false });
    expect(screen.queryByRole('link', { name: new RegExp(title) })).toBeNull();
    expect(apiFetch.mock.calls.some(([path]) => path === TOPIC_LIST_SETTING_PATH)).toBe(false);

    cleanup();
    apiFetch.mockClear();
    server.install();
    await renderView({ lng, role: 'viewer', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    await screen.findByTestId('general-settings');
    expect(apiFetch.mock.calls.some(([path]) => path === TOPIC_LIST_SETTING_PATH)).toBe(false);
  });

  it('shows exact copy, marks switch busy while saving, waits for PUT before announcing, and reverts on 503', async () => {
    const server = createTopicSettingServer(false);
    const put = deferred<Response>();
    server.setOnPut((next) => {
      server.enabled = next;
      return put.promise;
    });
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng, role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      await screen.findByRole('heading', { name: title, level: 1 });
      expect(screen.getByText(use)).toBeTruthy();
      expect(screen.getByText(summary)).toBeTruthy();
      expect(screen.getByText(description)).toBeTruthy();
      expect(server.getInits[0]?.cache).toBe('no-store');

      const toggle = screen.getByRole('switch', { name: use }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));
      expect(toggle.getAttribute('aria-checked')).toBe('false');
      expect(toggle.getAttribute('aria-busy')).toBeNull();

      fireEvent.click(toggle);
      // Switch flips immediately and marks busy, but list turnover MUST wait for the server answer.
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(toggle.getAttribute('aria-busy')).toBe('true');
      expect(changed.count()).toBe(0);

      await act(async () => {
        put.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
      // Post-loop reconcile GET uses cache:'no-store'.
      expect(server.getInits.length).toBeGreaterThanOrEqual(2);
      expect(server.getInits.every((init) => init?.cache === 'no-store')).toBe(true);

      // Failed turn-off (HTTP 503 {"code":"unavailable"}) keeps ON, shows error, and next tap works.
      server.setOnPut(() => answer({ code: 'unavailable' }, 503));
      fireEvent.click(toggle);
      expect((await screen.findByRole('alert')).textContent).toBe(saveFailed);
      await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(1);

      // Next tap succeeds when server recovers.
      server.setOnPut(null);
      fireEvent.click(toggle);
      await waitFor(() => expect(changed.count()).toBe(2));
      expect(toggle.getAttribute('aria-checked')).toBe('false');
      expect(screen.queryByRole('alert')).toBeNull();
    } finally {
      changed.stop();
    }
  });

  it('shows a Retry button on load failure and recovers when pressed', async () => {
    const server = createTopicSettingServer(false);
    server.setOnGet(() => answer({ code: 'unavailable' }, 503));
    server.install();

    await renderView({ lng, role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(loadFailed);
    const toggle = screen.getByRole('switch', { name: use }) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);

    const retryButton = within(alert).getByRole('button', { name: retryLabel }) as HTMLButtonElement;
    // Wait for .finally(() => setRetryingLoad(false)) so the Retry button is enabled before clicking.
    await waitFor(() => expect(retryButton.disabled).toBe(false));
    server.setOnGet(null);
    fireEvent.click(retryButton);
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('Settings › Experimental › Topics reconciliation, timeouts, and recovery', () => {
  it('serializes two quick turns and settles on the last requested value', async () => {
    const server = createTopicSettingServer(false);
    const firstPut = deferred<Response>();
    const secondPut = deferred<Response>();
    server.setOnPut((next) => {
      server.enabled = next;
      return server.putBodies.length === 1 ? firstPut.promise : secondPut.promise;
    });
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('false');

      expect(server.putBodies).toEqual([true]);
      expect(changed.count()).toBe(0);

      await act(async () => {
        firstPut.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(server.putBodies).toEqual([true, false]));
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
    const server = createTopicSettingServer(false);
    const firstPut = deferred<Response>();
    const secondPut = deferred<Response>();
    server.setOnPut((next) => {
      if (server.putBodies.length === 1) {
        server.enabled = next;
        return firstPut.promise;
      }
      return secondPut.promise;
    });
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      fireEvent.click(toggle);
      await act(async () => {
        firstPut.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(server.putBodies).toEqual([true, false]));

      await act(async () => {
        secondPut.resolve(answer({ code: 'unavailable' }, 503));
      });
      await screen.findByRole('alert');
      await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(1);
    } finally {
      changed.stop();
    }
  });

  it('coalesces three quick turns (ON -> OFF -> ON) into one PUT when the first already matches', async () => {
    const server = createTopicSettingServer(false);
    const firstPut = deferred<Response>();
    server.setOnPut((next) => {
      server.enabled = next;
      return firstPut.promise;
    });
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      fireEvent.click(toggle);
      fireEvent.click(toggle);
      expect(toggle.getAttribute('aria-checked')).toBe('true');

      await act(async () => {
        firstPut.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(server.putBodies).toEqual([true]);
      expect(toggle.getAttribute('aria-checked')).toBe('true');
    } finally {
      changed.stop();
    }
  });

  it('reconciles to ON when the PUT answer is lost after the server already committed ON (finding #1a)', async () => {
    const server = createTopicSettingServer(false);
    const put = deferred<Response>();
    server.setOnPut((next) => {
      server.enabled = next;
      return put.promise;
    });
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      // Server committed ON and broadcast experiments.changed while our PUT was still in flight,
      // then the HTTP response itself was dropped on the wire.
      act(() => {
        announceExperimentsChanged();
      });
      await act(async () => {
        put.reject(new TypeError('Failed to fetch'));
      });

      await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(screen.queryByRole('alert')).toBeNull();
      // Server state changed from false to true, so post-loop also announces turnover.
      expect(changed.count()).toBeGreaterThanOrEqual(2);
    } finally {
      changed.stop();
    }
  });

  it('reconciles to OFF when another device turns it OFF before our PUT ON answer arrives (finding #1b)', async () => {
    const server = createTopicSettingServer(false);
    const put = deferred<Response>();
    server.setOnPut((next) => {
      server.enabled = next;
      return put.promise;
    });
    server.install();

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));

    fireEvent.click(toggle);
    // Another device flips the server back to OFF and emits experiments.changed
    // while our earlier PUT ON answer is still on its way back.
    server.enabled = false;
    act(() => {
      announceExperimentsChanged();
    });
    await act(async () => {
      put.resolve(answer({ enabled: true }));
    });

    await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
    expect(toggle.getAttribute('aria-checked')).toBe('false');
  });

  it('times out a hanging PUT at 30 s, reconciles with the server, and accepts late events afterward (finding #2)', async () => {
    const server = createTopicSettingServer(false);
    let capturedSignal: AbortSignal | undefined;
    server.setOnPut((_next, init) => {
      capturedSignal = init?.signal ?? undefined;
      return new Promise<Response>(() => {});
    });
    server.install();

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));

    vi.useFakeTimers();
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(toggle.getAttribute('aria-busy')).toBe('true');

    // Before 30 s: still waiting and marked busy.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(TOPIC_LIST_PUT_TIMEOUT_MS - 1_000);
    });
    expect(toggle.getAttribute('aria-busy')).toBe('true');
    expect(capturedSignal?.aborted).toBe(false);

    // At 30 s: PUT aborts, post-loop GET reads server's false, busy clears, error shows.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(capturedSignal?.aborted).toBe(true);
    expect(toggle.getAttribute('aria-busy')).toBeNull();
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.getByRole('alert').textContent).toContain("Couldn't save the Topics setting");

    // Server later finishes committing ON and emits experiments.changed -> page follows it.
    server.enabled = true;
    await act(async () => {
      announceExperimentsChanged();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('re-reads when returning to the front while in a load error state (finding #3)', async () => {
    const server = createTopicSettingServer(true);
    server.setOnGet(() => answer({ code: 'unavailable' }, 503));
    server.install();

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const alert = await screen.findByRole('alert');
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
    // Wait for passive effects (errorKindRef) and Retry button settle before reactivating.
    await waitFor(() => expect((within(alert).getByRole('button', { name: 'Retry' }) as HTMLButtonElement).disabled).toBe(false));
    await act(async () => undefined);

    // Server comes back while user is away; returning the page to the front recovers automatically.
    server.setOnGet(null);
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    const visibilitySpy = vi.spyOn(document, 'visibilityState', 'get');
    visibilitySpy.mockReturnValue('hidden');
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    visibilitySpy.mockReturnValue('visible');
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });

    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('follows useTopicListEnabled() when another window changes it and the page GET fails (finding #4)', async () => {
    const server = createTopicSettingServer(false);
    server.install();

    const view = await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    // Another window turns it ON: GET fails, but `/api/session` updates `useTopicListEnabled()`.
    server.setOnGet(() => answer({ code: 'unavailable' }, 503));
    act(() => {
      announceExperimentsChanged();
    });
    view.setSessionTopicList(true);

    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
  });

  it('keeps ON, shows error, announces nothing, and lets the next tap succeed on 503 unavailable when turning OFF', async () => {
    const server = createTopicSettingServer(true);
    server.setOnPut(() => answer({ code: 'unavailable' }, 503));
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'zh', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: true });
      const toggle = screen.getByRole('switch', { name: '启用话题' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));
      expect(toggle.getAttribute('aria-checked')).toBe('true');

      fireEvent.click(toggle);
      expect((await screen.findByRole('alert')).textContent).toBe('没能保存话题设置，请重试。');
      await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(0);

      // Server recovers: next tap turns it OFF cleanly.
      server.setOnPut(null);
      fireEvent.click(toggle);
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(toggle.getAttribute('aria-checked')).toBe('false');
      expect(screen.queryByRole('alert')).toBeNull();
    } finally {
      changed.stop();
    }
  });

  it('re-reads status on an idle Topics page when another window emits experiments.changed', async () => {
    const server = createTopicSettingServer(false);
    server.install();

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    server.enabled = true;
    act(() => {
      announceExperimentsChanged();
    });
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
  });

  it('shows load error with enabled Retry if experiments.changed interrupts the first read and fails', async () => {
    const server = createTopicSettingServer(false);
    const firstGet = deferred<Response>();
    let getCalls = 0;
    server.setOnGet(() => {
      getCalls += 1;
      if (getCalls === 1) return firstGet.promise;
      return answer({ code: 'unavailable' }, 503);
    });
    server.install();

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
    expect(getCalls).toBe(1);

    // An event arrives while the first read is still pending; its replacement read fails.
    act(() => {
      announceExperimentsChanged();
    });
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain("Couldn't load the Topics setting.");
    const retryButton = within(alert).getByRole('button', { name: 'Retry' }) as HTMLButtonElement;
    // Wait for .finally(() => setRetryingLoad(false)) so the Retry button is enabled.
    await waitFor(() => expect(retryButton.disabled).toBe(false));
    expect(toggle.disabled).toBe(true);

    // Pressing Retry after the server recovers enables the switch and clears the alert.
    server.enabled = true;
    server.setOnGet(null);
    fireEvent.click(retryButton);
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('announces experiments.changed right after the last successful PUT without waiting for the follow-up GET', async () => {
    const server = createTopicSettingServer(false);
    const put = deferred<Response>();
    const followUpGet = deferred<Response>();
    let getCalls = 0;
    server.setOnGet(() => {
      getCalls += 1;
      return getCalls === 1 ? answer({ enabled: server.enabled }) : followUpGet.promise;
    });
    server.setOnPut((next) => {
      server.enabled = next;
      return put.promise;
    });
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
      const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      expect(changed.count()).toBe(0);

      await act(async () => {
        put.resolve(answer({ enabled: true }));
      });
      // App is told immediately after PUT answers, even while the follow-up GET is still in flight.
      await waitFor(() => expect(changed.count()).toBe(1));
      expect(getCalls).toBe(2);
      expect(toggle.getAttribute('aria-busy')).toBe('true');

      // Resolving the follow-up GET with the same state does not double-announce and clears busy.
      await act(async () => {
        followUpGet.resolve(answer({ enabled: true }));
      });
      await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
      expect(changed.count()).toBe(1);
    } finally {
      changed.stop();
    }
  });

  it('keeps the switch as the only in-flow child while the busy sign hangs beside it', async () => {
    const server = createTopicSettingServer(false);
    const put = deferred<Response>();
    server.setOnPut((next) => {
      server.enabled = next;
      return put.promise;
    });
    server.install();

    await renderView({ lng: 'en', role: 'owner', path: TOPICS_EXPERIMENT_PATH, topicList: false });
    const toggle = screen.getByRole('switch', { name: 'Use Topics' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));

    const wrapper = toggle.parentElement!;
    expect(wrapper.className.split(/\s+/)).toContain('relative');
    expect(Array.from(wrapper.children)).toEqual([toggle]);

    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-busy')).toBe('true');

    const children = Array.from(wrapper.children);
    const inFlowChildren = children.filter((child) => !child.className.split(/\s+/).includes('absolute'));
    const outOfFlowChildren = children.filter((child) => child.className.split(/\s+/).includes('absolute'));
    expect(inFlowChildren).toEqual([toggle]);
    expect(outOfFlowChildren).toHaveLength(1);
    expect(outOfFlowChildren[0].className.split(/\s+/)).toContain('pointer-events-none');
    expect(outOfFlowChildren[0].querySelector('svg')).not.toBeNull();

    await act(async () => {
      put.resolve(answer({ enabled: true }));
    });
    await waitFor(() => expect(toggle.getAttribute('aria-busy')).toBeNull());
    expect(Array.from(wrapper.children)).toEqual([toggle]);
  });
});
