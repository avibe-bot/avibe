/* @vitest-environment jsdom */

// Settings › Experimental › Rewrite the last message (`experimental.revise-latest`):
// owner-only row placed after Context rewrite, exact zh/en copy, off by default,
// session re-read via `announceExperimentsChanged` on saved or unclear PUT (not
// on refused PUT), and in-place shell turnover through `AuthGuard` without remount.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { useEffect, useState } from 'react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { AuthGuard } from '@/App';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { announceExperimentsChanged, EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { capabilitiesFor } from '@/lib/testing/instanceRoleCapabilities';
import { useReviseLatestEnabled } from '@/lib/useReviseLatestEnabled';
import { SettingsExperimentalPage } from './SettingsExperimentalPages';
import { REVISE_LATEST_SETTING_PATH } from './reviseLatestApi';

vi.hoisted(() => {
  vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })));
});

const { api, apiFetch, launchApp, status } = vi.hoisted(() => ({
  api: {
    getAuthSession: vi.fn(),
    getConfig: vi.fn(),
    mutateConfig: vi.fn(),
  },
  apiFetch: vi.fn(),
  launchApp: vi.fn(),
  status: { control: vi.fn() },
}));

vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => launchApp }));
vi.mock('@/context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/context/ApiContext')>()),
  useApi: () => api,
}));
vi.mock('@/context/StatusContext', () => ({ useStatus: () => status }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
// Isolate both native and fallback clipboard paths at their shared entry point.
vi.mock('@/lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/utils')>(),
  copyTextToClipboard: vi.fn(async () => true),
}));

const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });

function listenExperimentsChanged(): { count: () => number; stop: () => void } {
  let hits = 0;
  const onEvent = () => { hits += 1; };
  window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onEvent);
  return {
    count: () => hits,
    stop: () => window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onEvent),
  };
}

function createServer(initial = false) {
  let enabled = initial;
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
      if (path === REVISE_LATEST_SETTING_PATH && (!init?.method || init.method === 'GET')) {
        getInits.push(init);
        return onGet ? onGet(init) : answer({ enabled });
      }
      if (path === REVISE_LATEST_SETTING_PATH && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { enabled: boolean };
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
    getInits,
    setOnGet(fn: ((init?: RequestInit) => Promise<Response> | Response) | null) { onGet = fn; },
    setOnPut(fn: ((next: boolean, init?: RequestInit) => Promise<Response> | Response) | null) { onPut = fn; },
  };
}

async function renderExperimental(lng: 'en' | 'zh', role: InstanceAuthorizationValue['instanceRole'] = 'owner') {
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
  };
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider value={auth}>
        <MemoryRouter initialEntries={['/settings/experimental']}>
          <SettingsExperimentalPage />
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  api.getAuthSession.mockReset();
  api.getConfig.mockReset();
  window.localStorage.clear();
});

describe.each([
  {
    lng: 'zh' as const,
    title: '改写上一条消息',
    description: '实验中：你还没回复时，伙伴可以改写它的上一条消息，不再另发一条。',
    loadFailed: '没能读取「改写上一条消息」的设置，请重试。',
    saveFailed: '没能保存「改写上一条消息」的设置，请重试。',
  },
  {
    lng: 'en' as const,
    title: 'Rewrite the last message',
    description: 'Experimental: until you reply, a Bot can rewrite its last message instead of sending another.',
    loadFailed: "Couldn't load the setting for Rewrite the last message. Try again.",
    saveFailed: "Couldn't save the setting for Rewrite the last message. Try again.",
  },
])('Settings › Experimental › Rewrite the last message ($lng)', ({
  lng, title, description, loadFailed, saveFailed,
}) => {
  it('shows the owner-only row right after Context rewrite, off by default, and hides it for non-owners', async () => {
    const server = createServer(false);
    server.install();

    await renderExperimental(lng, 'member');
    await screen.findByRole('link', { name: lng === 'zh' ? /信息茧房/ : /Information cocoon/ });
    expect(screen.queryByText(title)).toBeNull();
    expect(apiFetch.mock.calls.some(([path]) => path === REVISE_LATEST_SETTING_PATH)).toBe(false);

    cleanup();
    apiFetch.mockClear();
    server.install();

    const { container } = await renderExperimental(lng, 'owner');
    await screen.findByText(title);
    expect(screen.getByText(description)).toBeTruthy();

    // Placed immediately after context-rewrite.
    const experiments = Array.from(container.querySelectorAll('[data-experiment]')).map(
      (el) => el.getAttribute('data-experiment'),
    );
    expect(experiments.indexOf('revise-latest')).toBe(experiments.indexOf('context-rewrite') + 1);

    const toggle = screen.getByRole('switch', { name: title }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(server.getInits[0]?.cache).toBe('no-store');
  });

  it('turns on, announces session re-read, and skips session re-read when PUT is refused (403/400)', async () => {
    const server = createServer(false);
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderExperimental(lng, 'owner');
      const toggle = screen.getByRole('switch', { name: title }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      fireEvent.click(toggle);
      await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
      expect(changed.count()).toBe(1);
      expect(apiFetch).toHaveBeenCalledWith(
        REVISE_LATEST_SETTING_PATH,
        expect.objectContaining({ method: 'PUT', body: JSON.stringify({ enabled: true }) }),
      );

      // Refused PUT (403 not_owner): stays ON, shows error, does NOT re-read setting or session.
      const getsBeforeRefusal = server.getInits.length;
      server.setOnPut(() => answer({ ok: false, code: 'not_owner' }, 403));
      fireEvent.click(toggle);
      expect((await screen.findByRole('alert')).textContent).toBe(saveFailed);
      expect(toggle.getAttribute('aria-checked')).toBe('true');
      expect(changed.count()).toBe(1);
      expect(server.getInits.length).toBe(getsBeforeRefusal);
    } finally {
      changed.stop();
    }
  });

  it('shows load error when initial GET fails', async () => {
    const server = createServer(false);
    server.setOnGet(() => answer({ ok: false, code: 'unavailable' }, 503));
    server.install();

    await renderExperimental(lng, 'owner');
    expect((await screen.findByRole('alert')).textContent).toBe(loadFailed);
    const toggle = screen.getByRole('switch', { name: title }) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
  });
});

describe('Settings › Experimental › Rewrite the last message unclear saves and live AuthGuard turnover', () => {
  it('re-reads setting and session after a PUT without a clear answer (503 unavailable or lost answer)', async () => {
    const server = createServer(false);
    server.setOnPut(() => answer({ ok: false, code: 'unavailable' }, 503));
    server.install();
    const changed = listenExperimentsChanged();

    try {
      await renderExperimental('en', 'owner');
      const toggle = screen.getByRole('switch', { name: 'Rewrite the last message' }) as HTMLButtonElement;
      await waitFor(() => expect(toggle.disabled).toBe(false));

      // 503 unavailable where server did not save: re-reads setting + session, stays off with error.
      fireEvent.click(toggle);
      await screen.findByRole('alert');
      await waitFor(() => expect(server.getInits.length).toBe(2));
      expect(changed.count()).toBe(1);
      expect(toggle.getAttribute('aria-checked')).toBe('false');

      // Dropped network answer after server actually committed ON: reconciles to ON + clears error.
      server.setOnPut((next) => {
        server.enabled = next;
        return Promise.reject(new TypeError('Failed to fetch'));
      });
      fireEvent.click(toggle);
      await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
      expect(server.getInits.length).toBe(3);
      expect(changed.count()).toBe(2);
      expect(screen.queryByRole('alert')).toBeNull();
    } finally {
      changed.stop();
    }
  });

  it('updates in place through AuthGuard without remounting the shell, losing input, or jumping on SSE echo', async () => {
    let serverEnabled = false;
    const ownerSession = (reviseLatest: boolean) => ({
      remote: false as const,
      authenticated: true as const,
      instance_kind: 'personal' as const,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      author_id: 'local',
      revise_latest: reviseLatest,
    });

    api.getConfig.mockResolvedValue({ mode: 'self_host', setup_state: { needs_setup: false } });
    api.getAuthSession.mockImplementation(async () => ownerSession(serverEnabled));
    const server = createServer(false);
    server.setOnPut((next) => {
      serverEnabled = next;
      server.enabled = next;
      return answer({ enabled: next });
    });
    server.install();

    const i18n = createInstance();
    await i18n.init({
      lng: 'en',
      resources: { en: { translation: en }, zh: { translation: zh } },
      interpolation: { escapeValue: false },
    });

    let mounts = 0;
    const MountedShell = () => {
      const enabled = useReviseLatestEnabled();
      const [draft, setDraft] = useState('');
      useEffect(() => { mounts += 1; }, []);
      return (
        <div>
          <div data-testid="revise-flag">{enabled ? 'on' : 'off'}</div>
          <input
            aria-label="Unsaved editor text"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
          <SettingsExperimentalPage />
        </div>
      );
    };

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/settings/experimental']}>
          <AuthGuard>
            <MountedShell />
          </AuthGuard>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect((await screen.findByTestId('revise-flag')).textContent).toBe('off');
    const toggle = screen.getByRole('switch', { name: 'Rewrite the last message' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(mounts).toBe(1);

    const input = screen.getByLabelText('Unsaved editor text') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'do not discard this edit' } });

    // Turning ON flips useReviseLatestEnabled in place without remounting or losing input.
    fireEvent.click(toggle);
    await waitFor(() => expect(screen.getByTestId('revise-flag').textContent).toBe('on'));
    expect(mounts).toBe(1);
    expect((screen.getByLabelText('Unsaved editor text') as HTMLInputElement).value).toBe('do not discard this edit');

    // Server SSE echo arrives immediately after local announce: shell still never remounts or jumps.
    act(() => {
      announceExperimentsChanged();
    });
    await waitFor(() => expect(api.getAuthSession.mock.calls.length).toBeGreaterThanOrEqual(3));
    expect(screen.getByTestId('revise-flag').textContent).toBe('on');
    expect(mounts).toBe(1);
    expect((screen.getByLabelText('Unsaved editor text') as HTMLInputElement).value).toBe('do not discard this edit');

    // Failed refused PUT does NOT trigger another /api/session read.
    const sessionCallsBeforeRefusal = api.getAuthSession.mock.calls.length;
    server.setOnPut(() => answer({ ok: false, code: 'invalid_payload' }, 400));
    fireEvent.click(toggle);
    await screen.findByRole('alert');
    expect(api.getAuthSession.mock.calls.length).toBe(sessionCallsBeforeRefusal);
    expect(screen.getByTestId('revise-flag').textContent).toBe('on');
    expect(mounts).toBe(1);
  });

  it('aborts an in-flight event-triggered GET when the user toggles so a stale read cannot overwrite the PUT result', async () => {
    const server = createServer(false);
    let resolveEventGet!: (response: Response) => void;
    let eventGetSignal: AbortSignal | undefined;
    let getCount = 0;
    server.setOnGet((init) => {
      getCount += 1;
      if (getCount === 1) return answer({ enabled: false });
      eventGetSignal = init?.signal ?? undefined;
      return new Promise<Response>((resolve) => {
        resolveEventGet = resolve;
      });
    });
    server.install();

    await renderExperimental('en', 'owner');
    const toggle = screen.getByRole('switch', { name: 'Rewrite the last message' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    // External experiments.changed starts a background GET that hangs.
    act(() => {
      announceExperimentsChanged();
    });
    await waitFor(() => expect(getCount).toBe(2));
    expect(eventGetSignal?.aborted).toBe(false);

    // User presses the toggle to ON before that event-triggered GET returns.
    fireEvent.click(toggle);
    expect(eventGetSignal?.aborted).toBe(true);
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));

    // Even if the stale GET resolves afterward with the old `false`, the switch stays ON.
    await act(async () => {
      resolveEventGet(answer({ enabled: false }));
    });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
  });

  it('does not let a slow initial mount GET overwrite a newer value brought by an event', async () => {
    const server = createServer(false);
    let resolveMountGet!: (response: Response) => void;
    let getCount = 0;
    server.setOnGet(() => {
      getCount += 1;
      if (getCount === 1) {
        return new Promise<Response>((resolve) => {
          resolveMountGet = resolve;
        });
      }
      return answer({ enabled: true });
    });
    server.install();

    await renderExperimental('en', 'owner');
    const toggle = screen.getByRole('switch', { name: 'Rewrite the last message' }) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
    await waitFor(() => expect(getCount).toBe(1));

    // An event arrives before the initial mount GET finishes and brings `true`.
    act(() => {
      announceExperimentsChanged();
    });
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('true');

    // The slow initial mount GET finally returns stale `false`: ignored.
    await act(async () => {
      resolveMountGet(answer({ enabled: false }));
    });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
  });

  it('reconciles with server truth when experiments.changed arrives while a PUT is in flight', async () => {
    const server = createServer(false);
    let resolvePut!: (response: Response) => void;
    server.setOnPut((next) => {
      server.enabled = next;
      return new Promise<Response>((resolve) => {
        resolvePut = resolve;
      });
    });
    server.install();

    await renderExperimental('en', 'owner');
    const toggle = screen.getByRole('switch', { name: 'Rewrite the last message' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    // Start PUT ON; before its HTTP answer returns, another owner window turns it OFF
    // and broadcasts experiments.changed.
    fireEvent.click(toggle);
    await waitFor(() => expect(resolvePut).toBeTypeOf('function'));
    server.enabled = false;
    act(() => {
      announceExperimentsChanged();
    });

    // Delayed PUT ON answer returns stale `true`; once the mutation settles, the hook
    // performs a fresh GET and reconciles the switch back to server truth (`false`).
    await act(async () => {
      resolvePut(answer({ enabled: true }));
    });
    await waitFor(() => expect(toggle.disabled).toBe(false));
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'));
    expect(server.getInits.length).toBeGreaterThanOrEqual(2);
  });
});
