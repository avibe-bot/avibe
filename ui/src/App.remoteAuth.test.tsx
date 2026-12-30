/* @vitest-environment jsdom */

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useEffect, useLayoutEffect, useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom';

import { AuthGuard } from './App';
import { ApiError } from './lib/apiClient/transport';
import { PetWindow } from './pet/PetWindow';
import { Summary } from './components/steps/Summary';
import { useInstanceAuthorization } from './context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from './lib/sessionInfo';
import { isOwnerOnlyPath } from './lib/adminNavigation';
import { announceExperimentsChanged } from './lib/experimentsChanged';
import { reportRemoteAuthorizationState, REMOTE_AUTH_STATE_EVENT } from './lib/remoteAuth';
import { useTopicListEnabled } from './lib/topicList/useTopicListEnabled';
import { apiFetch } from './lib/apiFetch';
import { DESKTOP_OPEN_SETTINGS_EVENT } from './lib/desktopShell';
import { DesktopSettingsCommand } from './components/DesktopSettingsCommand';
import { SettingsOverlayNavigationBoundary } from './components/settings/SettingsOverlayNavigationBoundary';
import { BOOT_SESSION_MAX_AGE_MS, readBootSession, recordBootSession } from './lib/bootSession';
import i18n from 'i18next';
import zhCatalog from './i18n/zh.json';
import topicListZhCatalog from './i18n/topicList/zh.json';
import * as topicListCopy from './i18n/topicList';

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

const api = vi.hoisted(() => ({
  getAuthSession: vi.fn(),
  getConfig: vi.fn(),
  mutateConfig: vi.fn(),
}));
const status = vi.hoisted(() => ({ control: vi.fn() }));

vi.mock('./context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./context/ApiContext')>()),
  useApi: () => api,
}));
vi.mock('./context/StatusContext', () => ({ useStatus: () => status }));
vi.mock('./context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

afterEach(() => {
  reportRemoteAuthorizationState('current');
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
  // The guard remembers its last confirmed outcome here; no test may inherit one.
  window.localStorage.clear();
  document.documentElement.removeAttribute('data-theme');
});

describe('AuthGuard loading surface', () => {
  function mountPending(path: string) {
    api.getAuthSession.mockReturnValue(new Promise(() => undefined));
    return render(
      <MemoryRouter initialEntries={[path]}>
        <AuthGuard><div>protected shell</div></AuthGuard>
      </MemoryRouter>,
    ).container;
  }

  it.each(['light', 'dark'])('fills a standalone app window with the themed app surface in %s mode', (theme) => {
    document.documentElement.dataset.theme = theme;
    for (const route of ['show/session.1', 'files', 'terminal', 'editor', 'library', 'models', 'preview']) {
      const windowBody = mountPending(`/apps/${route}?standalone=1`);
      expect(windowBody.querySelector('aside')).toBeNull();
      expect(screen.getByText('common.loading').matches('.h-full.w-full.bg-surface')).toBe(true);
      cleanup();
    }
  });

  it.each(['/', '/apps/files', '/chat/session.1?standalone=1'])('keeps the workbench sidebar on %s', (path) => {
    expect(mountPending(path).querySelector('aside')).toBeTruthy();
  });

  it('leaves the pet window empty', () => {
    expect(mountPending('/pet').firstChild).toBeNull();
  });
});

// A cold start renders the shell from the last outcome the server confirmed
// (docs/plans/web-ui-local-cache.md section 4.5). What must hold: the shell is
// there before the check answers, it goes the moment the check disagrees, and a
// contradicted or expired outcome is never used again.
describe('AuthGuard boot from the last confirmed outcome', () => {
  const member = {
    remote: true as const,
    authenticated: true as const,
    email: 'member@example.com',
    instance_kind: 'organization' as const,
    instance_role: 'viewer' as const,
    capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    authorization_state: 'current' as const,
    author_id: 'remote:member',
    // The instance reports when this browser's cookie expires (30 days out).
    session_expires_at: Math.floor(Date.now() / 1000) + 30 * 24 * 3600,
  };
  const mountGuard = () => render(
    <MemoryRouter initialEntries={['/']}>
      <AuthGuard><div>protected shell</div></AuthGuard>
    </MemoryRouter>,
  );
  const confirmOnce = async () => {
    api.getAuthSession.mockResolvedValueOnce(member);
    const view = mountGuard();
    expect(await screen.findByText('protected shell')).toBeTruthy();
    view.unmount();
  };

  it('AUTH-SETUP-139 renders the shell before the check answers, and keeps it when the check agrees', async () => {
    await confirmOnce();

    let answer: (value: typeof member) => void = () => {};
    api.getAuthSession.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    mountGuard();
    expect(screen.getByText('protected shell')).toBeTruthy();

    await act(async () => { answer(member); });
    expect(screen.getByText('protected shell')).toBeTruthy();
  });

  it('AUTH-SETUP-140 tears the shell down when the check disagrees, and waits for the server on the next start', async () => {
    await confirmOnce();

    let answer: (value: unknown) => void = () => {};
    api.getAuthSession.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const second = mountGuard();
    expect(screen.getByText('protected shell')).toBeTruthy();
    await act(async () => {
      answer({ ...member, capabilities: undefined, instance_role: undefined, authorization_state: 'revoked' });
    });
    expect(screen.queryByText('protected shell')).toBeNull();
    expect(screen.getByText('remoteAuthorization.revoked.title')).toBeTruthy();
    second.unmount();

    api.getAuthSession.mockReturnValueOnce(new Promise(() => {}));
    mountGuard();
    expect(screen.queryByText('protected shell')).toBeNull();
    expect(screen.getByText('common.loading')).toBeTruthy();
    // The wait draws the shell's outline with the brand (ui/design: system/boot/*), not a spinner.
    expect(screen.getAllByText('appShell.title').length).toBeGreaterThan(0);
    expect(document.querySelector('.animate-spin')).toBeNull();
  });

  it('AUTH-SETUP-141 keeps the gate a revocation put up when the check started before it answers ready', async () => {
    await confirmOnce();

    let answer: (value: typeof member) => void = () => {};
    api.getAuthSession.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    mountGuard();
    expect(screen.getByText('protected shell')).toBeTruthy();

    // A request from the mounted shell learns the reader was revoked.
    await act(async () => { reportRemoteAuthorizationState('revoked'); });
    expect(screen.getByText('remoteAuthorization.revoked.title')).toBeTruthy();

    // The check that left before the revocation answers with the old session.
    await act(async () => { answer(member); });
    expect(screen.queryByText('protected shell')).toBeNull();
    expect(screen.getByText('remoteAuthorization.revoked.title')).toBeTruthy();
    expect(readBootSession()).toBeNull();
  });

  it('does not record an answer from a check that started before another tab voided the record', async () => {
    await confirmOnce();
    let answer: (value: typeof member) => void = () => {};
    api.getAuthSession.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    mountGuard();

    // Another tab (same origin storage, its own module state) learns the reader
    // was revoked, or signs out, and forgets the record while this check is out.
    vi.resetModules();
    const otherTab = await import('./lib/bootSession');
    otherTab.forgetBootSession();

    await act(async () => { answer(member); });
    expect(readBootSession()).toBeNull();
  });

  it('keeps the replay provisional while the guard retries a failed session read', async () => {
    await confirmOnce();
    const readsBefore = api.getAuthSession.mock.calls.length;
    const seen: Array<boolean | undefined> = [];
    const Probe = () => {
      const { provisional } = useInstanceAuthorization();
      useEffect(() => { seen.push(provisional); });
      return <div>protected shell</div>;
    };
    let answerRetry: (value: typeof member) => void = () => {};
    api.getAuthSession
      .mockRejectedValueOnce(new Error('network'))
      .mockReturnValueOnce(new Promise((resolve) => { answerRetry = resolve; }));
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard><Probe /></AuthGuard>
      </MemoryRouter>,
    );
    // The first read has failed and the retry is out: still the replay.
    await act(async () => undefined);
    expect(api.getAuthSession.mock.calls.length - readsBefore).toBe(2);
    expect(seen.at(-1)).toBe(true);

    await act(async () => { answerRetry(member); });
    await act(async () => undefined);
    expect(seen.at(-1)).toBe(false);
    consoleError.mockRestore();
  });

  describe('in the iPhone App, an instance that cannot be reached', () => {
    const nativeBridge = {
      contract: 1, platform: 'ios', shellVersion: 'test', capabilities: {},
      call: vi.fn(), on: vi.fn(() => () => undefined),
    };
    const owner = { ...member, instance_role: 'owner' as const, capabilities: OWNER_INSTANCE_CAPABILITIES };
    const SetupRoute = () => <div>setup wizard</div>;
    const mountRoutes = () => render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route path="/setup" element={<SetupRoute />} />
          <Route path="/*" element={<AuthGuard><div>protected shell</div></AuthGuard>} />
        </Routes>
      </MemoryRouter>,
    );
    const inTheApp = () => {
      Object.defineProperty(window, 'avibeNative', { value: nativeBridge, configurable: true });
    };
    afterEach(() => {
      Reflect.deleteProperty(window, 'avibeNative');
      api.getAuthSession.mockReset();
      api.getConfig.mockReset();
    });

    // The App shows the instance's last page from its cache; a check that
    // cannot reach the instance (no network, a timeout, a 5xx such as a down
    // tunnel's 530) is no answer, so the replayed shell stays and is checked
    // again when the network comes back, never torn down to setup.
    it.each([
      ['no network', new TypeError('Failed to fetch')],
      ['a down tunnel (530)', Object.assign(new Error('Request failed: /api/session (530)'), { status: 530 })],
      ['a server error (503)', Object.assign(new Error('Request failed: /api/session (503)'), { status: 503 })],
    ])('AUTH-SETUP-187 keeps the replayed shell on %s and checks again on reconnect', async (_name, failure) => {
      await confirmOnce();
      inTheApp();
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
      api.getAuthSession.mockRejectedValueOnce(failure).mockRejectedValueOnce(failure);
      mountRoutes();
      await act(async () => undefined);
      await act(async () => undefined);
      expect(screen.getByText('protected shell')).toBeTruthy();
      expect(screen.queryByText('setup wizard')).toBeNull();
      expect(readBootSession()).not.toBeNull();
      const reads = api.getAuthSession.mock.calls.length;

      api.getAuthSession.mockResolvedValueOnce(member);
      await act(async () => { window.dispatchEvent(new Event('online')); });
      await act(async () => undefined);
      expect(api.getAuthSession.mock.calls.length).toBe(reads + 1);
      expect(screen.getByText('protected shell')).toBeTruthy();
      expect(screen.queryByText('setup wizard')).toBeNull();
      consoleError.mockRestore();
    });

    it('keeps the replayed shell on 503 remote_access_host_mismatch from /api/session and checks again, while 503 remote_access_credentials_corrupt goes straight to AccessBlocked', async () => {
      await confirmOnce();
      inTheApp();
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
      const consoleWarn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      const hostMismatch = new ApiError('Request failed: /api/session (503)', 503, 'remote_access_host_mismatch');
      api.getAuthSession.mockRejectedValueOnce(hostMismatch).mockRejectedValueOnce(hostMismatch);

      const kept = mountRoutes();
      await act(async () => undefined);
      await act(async () => undefined);
      expect(screen.getByText('protected shell')).toBeTruthy();
      expect(screen.queryByText('accessBlocked.title')).toBeNull();
      expect(readBootSession()).not.toBeNull();
      const reads = api.getAuthSession.mock.calls.length;

      api.getAuthSession.mockResolvedValueOnce(member);
      await act(async () => { window.dispatchEvent(new Event('online')); });
      await act(async () => undefined);
      expect(api.getAuthSession.mock.calls.length).toBe(reads + 1);
      expect(screen.getByText('protected shell')).toBeTruthy();
      kept.unmount();

      // Beside it: 503 remote_access_credentials_corrupt from /api/session goes straight to its gate.
      api.getAuthSession.mockRejectedValueOnce(
        new ApiError('Request failed: /api/session (503)', 503, 'remote_access_credentials_corrupt'),
      );
      mountRoutes();
      expect(await screen.findByText('accessBlocked.remoteCredentialsCorrupt.title')).toBeTruthy();
      expect(screen.queryByText('protected shell')).toBeNull();
      expect(readBootSession()).toBeNull();
      consoleWarn.mockRestore();
      consoleError.mockRestore();
    });

    it('AUTH-SETUP-188 keeps the owner\'s replayed shell when only the setup check could not reach the instance', async () => {
      api.getAuthSession.mockResolvedValueOnce(owner);
      api.getConfig.mockResolvedValueOnce({ mode: 'self_host', setup_state: { needs_setup: false } });
      const first = mountRoutes();
      expect(await screen.findByText('protected shell')).toBeTruthy();
      first.unmount();
      expect(readBootSession()).not.toBeNull();

      inTheApp();
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
      // The session answers; the config read never reaches the instance.
      api.getAuthSession.mockResolvedValue(owner);
      api.getConfig.mockRejectedValueOnce(
        Object.assign(new Error('Request failed: /api/config (530)'), { status: 530 }),
      );
      mountRoutes();
      await act(async () => undefined);
      await act(async () => undefined);
      expect(screen.getByText('protected shell')).toBeTruthy();
      expect(screen.queryByText('setup wizard')).toBeNull();
      consoleError.mockRestore();
    });

    it('AUTH-SETUP-188 keeps the owner\'s shell across repeated unreachable checks, and answers a refusal already received', async () => {
      api.getAuthSession.mockResolvedValueOnce(owner);
      api.getConfig.mockResolvedValueOnce({ mode: 'self_host', setup_state: { needs_setup: false } });
      const first = mountRoutes();
      expect(await screen.findByText('protected shell')).toBeTruthy();
      first.unmount();

      inTheApp();
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
      const down = Object.assign(new Error('Request failed: /api/config (530)'), { status: 530 });
      // The session answers, then the config read and the retried session
      // read both cannot reach the instance; and again on the recheck.
      api.getAuthSession
        .mockResolvedValueOnce(owner).mockRejectedValueOnce(new TypeError('Failed to fetch'))
        .mockResolvedValueOnce(owner).mockRejectedValueOnce(new TypeError('Failed to fetch'));
      api.getConfig.mockRejectedValueOnce(down).mockRejectedValueOnce(down);
      const app = mountRoutes();
      await act(async () => undefined);
      await act(async () => undefined);
      expect(screen.getByText('protected shell')).toBeTruthy();
      await act(async () => { window.dispatchEvent(new Event('online')); });
      await act(async () => undefined);
      await act(async () => undefined);
      expect(screen.getByText('protected shell')).toBeTruthy();
      expect(screen.queryByText('setup wizard')).toBeNull();
      app.unmount();

      // A refusal already received is answered, even if the retry then
      // cannot reach the instance.
      await confirmOnce();
      api.getAuthSession.mockReset();
      api.getConfig.mockReset();
      api.getAuthSession.mockResolvedValueOnce(owner).mockRejectedValueOnce(new TypeError('Failed to fetch'));
      api.getConfig.mockRejectedValueOnce(Object.assign(new Error('Request failed: /api/config (404)'), { status: 404 }));
      mountRoutes();
      expect(await screen.findByText('setup wizard')).toBeTruthy();
      consoleError.mockRestore();
    });

    it('AUTH-SETUP-189 still goes to setup in a browser, without a replayed shell, and on a definite refusal', async () => {
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
      const failure = new TypeError('Failed to fetch');

      // A browser: unchanged.
      await confirmOnce();
      api.getAuthSession.mockRejectedValueOnce(failure).mockRejectedValueOnce(failure);
      const browser = mountRoutes();
      expect(await screen.findByText('setup wizard')).toBeTruthy();
      browser.unmount();

      // The App with no replayed shell (no confirmed outcome): unchanged.
      window.localStorage.clear();
      inTheApp();
      api.getAuthSession.mockRejectedValueOnce(failure).mockRejectedValueOnce(failure);
      const fresh = mountRoutes();
      expect(await screen.findByText('setup wizard')).toBeTruthy();
      fresh.unmount();

      // The App, the instance answering that the owner's config is missing.
      await confirmOnce();
      api.getAuthSession.mockResolvedValue(owner);
      api.getConfig.mockRejectedValue(Object.assign(new Error('Request failed: /api/config (404)'), { status: 404 }));
      mountRoutes();
      expect(await screen.findByText('setup wizard')).toBeTruthy();
      consoleError.mockRestore();
    });
  });

  it('AUTH-SETUP-142 boots only until the session expires: its reported expiry, else not for a remote session', () => {
    const day = 24 * 60 * 60 * 1000;
    const nowSeconds = () => Math.floor(Date.now() / 1000);
    const startsWithShell = () => {
      api.getAuthSession.mockReturnValueOnce(new Promise(() => {}));
      const view = mountGuard();
      const shown = screen.queryByText('protected shell') !== null;
      view.unmount();
      return shown;
    };
    const { session_expires_at: _expiry, ...withoutExpiry } = member;

    // A 30-day session recorded three days ago is still live.
    recordBootSession({ ...member, session_expires_at: nowSeconds() + 27 * 24 * 3600 }, Date.now() - 3 * day);
    expect(startsWithShell()).toBe(true);

    // Its reported expiry has passed.
    recordBootSession({ ...member, session_expires_at: nowSeconds() - 1 }, Date.now() - 3 * day);
    expect(startsWithShell()).toBe(false);

    // An instance that does not report the expiry: nothing bounds the cookie,
    // so a remote session is not replayed even a minute later.
    recordBootSession(withoutExpiry, Date.now() - 60 * 1000);
    expect(startsWithShell()).toBe(false);

    // A local session has no credential to outlive: the fixed window applies.
    const local = { remote: false as const, instance_kind: null, author_id: 'local' };
    recordBootSession(local, Date.now() - 11 * 60 * 60 * 1000);
    expect(startsWithShell()).toBe(true);
    recordBootSession(local, Date.now() - BOOT_SESSION_MAX_AGE_MS - 1);
    expect(startsWithShell()).toBe(false);
  });
});

describe('AuthGuard remote authorization recovery', () => {
  it('refreshes the session when an in-shell outage recovers in the same tick', async () => {
    const session = {
      remote: true as const,
      authenticated: true as const,
      email: 'member@example.com',
      instance_kind: 'organization' as const,
      instance_role: 'viewer' as const,
      capabilities: {
        ...DENIED_INSTANCE_CAPABILITIES,
        can_read_instance: true,
      },
      authorization_state: 'current' as const,
    };
    api.getAuthSession.mockResolvedValue(session);
    let recoveryReported = false;

    const SameTickRecoverySignal = () => {
      useLayoutEffect(() => {
        if (recoveryReported) return;
        recoveryReported = true;
        window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, {
          detail: { state: 'unavailable' },
        }));
        window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, {
          detail: { state: 'current' },
        }));
      }, []);
      return <div>protected shell</div>;
    };

    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard><SameTickRecoverySignal /></AuthGuard>
      </MemoryRouter>,
    );

    await waitFor(() => expect(api.getAuthSession).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('protected shell')).toBeTruthy();
  });

  it('automatically probes again after an unavailable cold load', async () => {
    vi.useFakeTimers();
    api.getAuthSession
      .mockResolvedValueOnce({
        remote: true,
        authenticated: true,
        email: 'member@example.com',
        instance_kind: 'organization',
        authorization_state: 'unavailable',
      })
      .mockResolvedValue({
        remote: true,
        authenticated: true,
        email: 'member@example.com',
        instance_kind: 'organization',
        instance_role: 'viewer',
        capabilities: {
          ...DENIED_INSTANCE_CAPABILITIES,
          can_read_instance: true,
        },
        authorization_state: 'current',
      });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      json: async () => ({
        remote: true,
        authenticated: true,
        authorization_state: 'current',
      }),
    }));

    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard><div>protected shell</div></AuthGuard>
      </MemoryRouter>,
    );
    await act(async () => undefined);
    expect(screen.getByText('remoteAuthorization.unavailable.body')).toBeTruthy();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    await act(async () => undefined);

    expect(api.getAuthSession).toHaveBeenCalledTimes(2);
    expect(screen.getByText('protected shell')).toBeTruthy();
  });
});

// A signal asks the guard to check again. The shell that is up is not the price of
// that check: 3.2.10 unmounted the whole app for every `changed`, and a page that
// read on mount what made the signal (Settings › Devices) remounted without end.
describe('AuthGuard checks a signal behind the mounted shell', () => {
  const member = {
    remote: true as const,
    authenticated: true as const,
    email: 'member@example.com',
    instance_kind: 'personal' as const,
    instance_role: 'viewer' as const,
    capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    authorization_state: 'current' as const,
    author_id: 'remote:member',
    session_expires_at: 1_900_000_000,
    access_digest: 'digest-1',
  };
  let mounts = 0;
  const Shell = () => {
    useEffect(() => { mounts += 1; }, []);
    const { capabilities } = useInstanceAuthorization();
    return <div>{capabilities.can_manage_projects ? 'shell with projects' : 'shell'}</div>;
  };
  const mountShell = async () => {
    mounts = 0;
    api.getAuthSession.mockResolvedValueOnce(member);
    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route path="/setup" element={<div>setup wizard</div>} />
          <Route path="/*" element={<AuthGuard><Shell /></AuthGuard>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText('shell')).toBeTruthy();
    await waitFor(() => expect(mounts).toBe(1));
  };
  const signal = (state: string) => act(async () => {
    window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, { detail: { state } }));
  });
  afterEach(() => api.getAuthSession.mockReset());

  it('AUTH-SETUP-190 keeps the shell mounted through a changed signal whose check answers the same authority', async () => {
    await mountShell();
    let answer: (value: unknown) => void = () => {};
    api.getAuthSession.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));

    await signal('changed');
    expect(api.getAuthSession).toHaveBeenCalledTimes(2);
    expect(screen.getByText('shell')).toBeTruthy();
    expect(screen.queryByText('common.loading')).toBeNull();

    // Only the expiry slid, as it does on every read.
    await act(async () => { answer({ ...member, session_expires_at: member.session_expires_at + 60 }); });
    expect(screen.getByText('shell')).toBeTruthy();
    expect(mounts).toBe(1);
  });

  it('AUTH-SETUP-191 mounts the shell again once under another authority, and gates an access that was removed', async () => {
    await mountShell();

    api.getAuthSession.mockResolvedValueOnce({
      ...member, capabilities: { ...member.capabilities, can_manage_projects: true }, access_digest: 'digest-2',
    });
    await signal('changed');
    expect(await screen.findByText('shell with projects')).toBeTruthy();
    await waitFor(() => expect(mounts).toBe(2));

    api.getAuthSession.mockResolvedValueOnce({
      remote: true, authenticated: true, email: member.email, instance_kind: 'personal', authorization_state: 'revoked',
    });
    await signal('changed');
    expect(await screen.findByText('remoteAuthorization.revoked.title')).toBeTruthy();
    expect(screen.queryByText('shell with projects')).toBeNull();
  });

  it('turns an experiment over in the mounted shell, both ways, and the last of two quick turns counts', async () => {
    const TopicListProbe = () => {
      useEffect(() => { mounts += 1; }, []);
      return <label>{useTopicListEnabled() ? 'topics' : 'projects'}<input aria-label="draft" /></label>;
    };
    mounts = 0;
    api.getAuthSession.mockResolvedValueOnce(member);
    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard><TopicListProbe /></AuthGuard>
      </MemoryRouter>,
    );
    expect(await screen.findByText('projects')).toBeTruthy();
    // Wait for passive effects so AuthGuard's guardStatusRef has committed 'ready' before the event.
    await waitFor(() => expect(mounts).toBe(1));
    const draft = screen.getByLabelText('draft') as HTMLInputElement;
    draft.value = 'half a sentence';

    const answers: ((value: unknown) => void)[] = [];
    api.getAuthSession.mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
    const change = () => act(async () => { announceExperimentsChanged(); });
    await change();
    await act(async () => { answers[0]({ ...member, topic_list: true }); });
    expect(screen.getByText('topics')).toBeTruthy();

    // Off, and on again before the first answer: it lands late and is not taken.
    await change();
    await change();
    await act(async () => { answers[2]({ ...member, topic_list: true }); });
    await act(async () => { answers[1](member); });
    expect(screen.getByText('topics')).toBeTruthy();
    await change();
    await act(async () => { answers[3](member); });
    expect(screen.getByText('projects')).toBeTruthy();
    expect(mounts).toBe(1);
    expect(screen.getByLabelText('draft')).toBe(draft);
    expect(draft.value).toBe('half a sentence');
  });

  it('AUTH-SETUP-192 starts three checks a minute for signals that keep coming, holds the rest, and follows them once', async () => {
    await mountShell();
    vi.useFakeTimers();
    const warned = vi.spyOn(console, 'warn').mockImplementation(() => {});
    api.getAuthSession.mockResolvedValue(member);

    for (let n = 0; n < 12; n += 1) await signal('changed');
    expect(api.getAuthSession).toHaveBeenCalledTimes(1 + 3);
    expect(mounts).toBe(1);
    expect(screen.getByText('shell')).toBeTruthy();
    expect(screen.getByText('remoteAuthorization.unavailable.body')).toBeTruthy();
    expect(warned).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(api.getAuthSession).toHaveBeenCalledTimes(1 + 3 + 1);
    expect(screen.queryByText('remoteAuthorization.unavailable.body')).toBeNull();
    expect(mounts).toBe(1);
    warned.mockRestore();
  });

  const hold = async () => {
    api.getAuthSession.mockResolvedValue(member);
    for (let n = 0; n < 4; n += 1) await signal('changed');
    expect(screen.getByText('remoteAuthorization.unavailable.body')).toBeTruthy();
  };

  it('AUTH-SETUP-194 never holds a signal that ends access, and a late answer does not reopen the shell', async () => {
    await mountShell();
    const warned = vi.spyOn(console, 'warn').mockImplementation(() => {});
    // A check that left before the revocation, still out when it arrives.
    let answer: (value: unknown) => void = () => {};
    api.getAuthSession.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    await signal('changed');
    await hold();

    await signal('revoked');
    expect(screen.getByText('remoteAuthorization.revoked.title')).toBeTruthy();
    expect(screen.queryByText('shell')).toBeNull();

    await act(async () => { answer(member); });
    expect(screen.getByText('remoteAuthorization.revoked.title')).toBeTruthy();
    expect(screen.queryByText('shell')).toBeNull();
    warned.mockRestore();
  });

  it('AUTH-SETUP-195 takes the shell down when the check behind it answers signed out', async () => {
    await mountShell();
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    api.getAuthSession.mockResolvedValueOnce({ remote: true, authenticated: false });

    await signal('changed');
    await waitFor(() => expect(screen.queryByText('shell')).toBeNull());
    expect(screen.queryByText('remoteAuthorization.unavailable.body')).toBeNull();
    consoleError.mockRestore();
  });

  it('AUTH-SETUP-196 applies a narrower role sent during a hold when the hold ends, whatever the wall clock did', async () => {
    await mountShell();
    vi.useFakeTimers();
    const warned = vi.spyOn(console, 'warn').mockImplementation(() => {});
    api.getAuthSession.mockResolvedValueOnce({
      ...member, capabilities: { ...member.capabilities, can_manage_projects: true }, access_digest: 'digest-2',
    });
    await signal('changed');
    expect(screen.getByText('shell with projects')).toBeTruthy();
    await hold();

    // The role was narrowed while signals were held, and the device clock stepped back an hour.
    api.getAuthSession.mockResolvedValue(member);
    vi.setSystemTime(Date.now() - 3_600_000);
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(screen.getByText('shell')).toBeTruthy();
    expect(screen.queryByText('shell with projects')).toBeNull();
    expect(screen.queryByText('remoteAuthorization.unavailable.body')).toBeNull();
    warned.mockRestore();
  });

  it('AUTH-SETUP-198 reads the session anew for a signal, never joining a read that left before it', async () => {
    await mountShell();
    const answers: Array<(session: unknown) => void> = [];
    const realFetch = globalThis.fetch;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => {
      answers.push((session) => resolve(new Response(JSON.stringify(session), { status: 200, headers: { 'Content-Type': 'application/json' } })));
    })));
    // The guard's own read, as the app wires it: through the shared single-flight GET.
    api.getAuthSession.mockImplementation(() => apiFetch('/api/session').then((response) => response.json()));
    // Another reader's session read (a stream catch-up) is on its way when the authority changes.
    const earlier = apiFetch('/api/session').then((response) => response.json());
    await waitFor(() => expect(answers).toHaveLength(1));

    await signal('changed');
    await waitFor(() => expect(answers).toHaveLength(2));
    // The read from before answers with what was true then; the guard's own carries the change.
    await act(async () => {
      answers[0](member);
      answers[1]({ ...member, capabilities: { ...member.capabilities, can_manage_projects: true }, access_digest: 'digest-2' });
      await earlier;
    });
    expect(await screen.findByText('shell with projects')).toBeTruthy();
    vi.stubGlobal('fetch', realFetch);
  });

  it('AUTH-SETUP-197 does not take a replayed shell for a confirmed one when a signal lands during its first check', async () => {
    await mountShell();
    cleanup();
    // The next start replays the recorded session; its first check is still out when a signal arrives.
    api.getAuthSession.mockReturnValueOnce(new Promise(() => {})).mockResolvedValueOnce({
      remote: true, authenticated: true, email: member.email, instance_kind: 'personal', authorization_state: 'unavailable',
    });
    render(<MemoryRouter initialEntries={['/']}><AuthGuard><Shell /></AuthGuard></MemoryRouter>);
    expect(screen.getByText('shell')).toBeTruthy();

    await signal('changed');
    // No verdict has confirmed the replay this start: it goes to the gate, as a first check does.
    expect(await screen.findByText('remoteAuthorization.unavailable.title')).toBeTruthy();
    expect(screen.queryByText('shell')).toBeNull();
  });

  it.each([
    ['cannot reach the instance', () => {
      const failure = new TypeError('Failed to fetch');
      api.getAuthSession.mockRejectedValueOnce(failure).mockRejectedValueOnce(failure);
    }],
    ['is answered that access cannot be verified now', () => {
      api.getAuthSession.mockResolvedValueOnce({
        remote: true, authenticated: true, email: member.email, instance_kind: 'personal', authorization_state: 'unavailable',
      });
    }],
  ])('AUTH-SETUP-193 keeps the shell, with the unavailable notice, when the check %s', async (_name, arrange) => {
    await mountShell();
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    arrange();

    await signal('changed');
    expect(await screen.findByText('remoteAuthorization.unavailable.body')).toBeTruthy();
    expect(screen.getByText('shell')).toBeTruthy();
    expect(screen.queryByText('setup wizard')).toBeNull();
    expect(screen.queryByText('remoteAuthorization.unavailable.title')).toBeNull();
    await act(async () => undefined);
    expect(mounts).toBe(1);
    consoleError.mockRestore();
  });
});

const CapabilityProbe = () => {
  const { capabilities } = useInstanceAuthorization();
  return <div>{capabilities.can_manage_instance ? 'owner-shell' : 'denied-shell'}</div>;
};

const OwnerOnlyGate = () => {
  const { capabilities } = useInstanceAuthorization();
  if (isOwnerOnlyPath('/settings/diagnostics') && !capabilities.can_manage_instance) {
    return <Navigate to="/" replace />;
  }
  return <div>diagnostics-page</div>;
};

describe('AuthGuard setup-bypass authorization', () => {
  const localOwnerSession = {
    remote: false as const,
    instance_kind: 'personal' as const,
    instance_role: 'owner' as const,
    capabilities: OWNER_INSTANCE_CAPABILITIES,
  };

  it.each(['/settings/diagnostics', '/settings/diagnostics/logs'])(
    'keeps the instance owner on %s instead of treating the setup bypass as denied',
    async (path) => {
      api.getAuthSession.mockResolvedValue(localOwnerSession);
      api.getConfig.mockResolvedValue({
        mode: 'v2',
        setup_state: { needs_setup: false },
      });

      render(
        <MemoryRouter initialEntries={[path]}>
          <AuthGuard>
            <CapabilityProbe />
          </AuthGuard>
        </MemoryRouter>,
      );

      expect(await screen.findByText('owner-shell')).toBeTruthy();
      expect(screen.queryByText('denied-shell')).toBeNull();
    },
  );

  it('lets an owner open Diagnostics without bouncing home', async () => {
    api.getAuthSession.mockResolvedValue(localOwnerSession);
    api.getConfig.mockResolvedValue({
      mode: 'v2',
      setup_state: { needs_setup: false },
    });

    render(
      <MemoryRouter initialEntries={['/settings/diagnostics']}>
        <AuthGuard>
          <Routes>
            <Route path="/settings/diagnostics" element={<OwnerOnlyGate />} />
            <Route path="/" element={<div>workbench-home</div>} />
          </Routes>
        </AuthGuard>
      </MemoryRouter>,
    );

    expect(await screen.findByText('diagnostics-page')).toBeTruthy();
    expect(screen.queryByText('workbench-home')).toBeNull();
  });

  it('lets an authenticated owner open Model Hub before setup without completing setup', async () => {
    api.getAuthSession.mockResolvedValue(localOwnerSession);
    api.getConfig.mockResolvedValue({
      mode: 'v2',
      setup_state: { needs_setup: true },
      capabilities: { model_hub: { enabled: true } },
    });

    render(
      <MemoryRouter initialEntries={['/settings/models']}>
        <AuthGuard>
          <div>model-hub-page</div>
        </AuthGuard>
      </MemoryRouter>,
    );

    expect(await screen.findByText('model-hub-page')).toBeTruthy();
    expect(api.getConfig).toHaveBeenCalledOnce();
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });
});

describe('AuthGuard on the desktop pet route', () => {
  const localOwnerSession = {
    remote: false as const,
    instance_kind: 'personal' as const,
    instance_role: 'owner' as const,
    capabilities: OWNER_INSTANCE_CAPABILITIES,
  };

  it('renders the pet with its authorization while setup is pending, without the wizard', async () => {
    api.getAuthSession.mockResolvedValue(localOwnerSession);
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: true } });

    render(
      <MemoryRouter initialEntries={['/pet']}>
        <AuthGuard>
          <Routes>
            <Route path="/pet" element={<CapabilityProbe />} />
            <Route path="/setup" element={<div>setup-wizard</div>} />
          </Routes>
        </AuthGuard>
      </MemoryRouter>,
    );

    expect(await screen.findByText('owner-shell')).toBeTruthy();
    expect(screen.queryByText('setup-wizard')).toBeNull();
  });

  it('keeps the transparent pet style while authorization is still loading', async () => {
    api.getAuthSession.mockReturnValue(new Promise(() => undefined));

    render(
      <MemoryRouter initialEntries={['/pet']}>
        <PetWindow>
          <AuthGuard>
            <CapabilityProbe />
          </AuthGuard>
        </PetWindow>
      </MemoryRouter>,
    );

    expect(document.documentElement.classList.contains('pet-window')).toBe(true);
    expect(screen.queryByText('common.loading')).toBeNull();
    expect(document.querySelector('.bg-bg')).toBeNull();
  });

  it('does not render the pet without a session, and checks again when the page comes back', async () => {
    let focused = true;
    const hasFocus = vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);
    api.getAuthSession
      .mockRejectedValueOnce(new Error('offline'))
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue(localOwnerSession);
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: false } });

    render(
      <MemoryRouter initialEntries={['/pet']}>
        <AuthGuard>
          <CapabilityProbe />
        </AuthGuard>
      </MemoryRouter>,
    );

    await waitFor(() => expect(api.getAuthSession).toHaveBeenCalledTimes(2));
    await act(async () => new Promise((resolve) => setTimeout(resolve, 10)));
    expect(screen.queryByText('denied-shell')).toBeNull();
    expect(screen.queryByText('owner-shell')).toBeNull();

    act(() => {
      focused = false;
      window.dispatchEvent(new Event('blur'));
    });
    act(() => {
      focused = true;
      window.dispatchEvent(new Event('focus'));
    });

    expect(await screen.findByText('owner-shell')).toBeTruthy();
    hasFocus.mockRestore();
  });
});

describe('AuthGuard General Settings over setup', () => {
  // AUTH-SETUP-125
  it('opens the desktop Settings request over the wizard without leaving it', async () => {
    api.getAuthSession.mockResolvedValue({
      remote: false,
      instance_kind: 'personal',
      instance_role: 'owner',
      capabilities: OWNER_INSTANCE_CAPABILITIES,
    });
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: true } });
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
    const mounts = { count: 0 };
    const SetupSurface = () => {
      const { pathname } = useLocation();
      useEffect(() => { mounts.count += 1; }, []);
      return <div>at {pathname}</div>;
    };

    const addListener = vi.spyOn(window, 'addEventListener');

    try {
      render(
        <MemoryRouter initialEntries={['/setup']}>
          <AuthGuard>
            <SettingsOverlayNavigationBoundary desktop>
              <DesktopSettingsCommand />
              <SetupSurface />
            </SettingsOverlayNavigationBoundary>
          </AuthGuard>
        </MemoryRouter>,
      );
      expect(await screen.findByText('at /setup')).toBeTruthy();
      // The command listens from a passive effect, which can still be pending after the
      // commit that shows the wizard; the shell's event is only answered once it listens.
      await waitFor(() => expect(addListener).toHaveBeenCalledWith(DESKTOP_OPEN_SETTINGS_EVENT, expect.any(Function)));

      act(() => {
        window.dispatchEvent(new Event(DESKTOP_OPEN_SETTINGS_EVENT, { cancelable: true }));
      });

      expect(await screen.findByText('at /settings/general')).toBeTruthy();
      expect(mounts.count).toBe(1);
      expect(api.getConfig).toHaveBeenCalledOnce();
    } finally {
      addListener.mockRestore();
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    }
  });
});

describe('AuthGuard setup access parity (AUTH-SETUP-405)', () => {
  const managers = [
    { remote: false, instance_kind: 'personal', instance_role: 'owner' },
    { remote: true, instance_kind: 'personal', instance_role: 'owner' },
    { remote: true, instance_kind: 'organization', instance_role: 'owner' },
    { remote: true, instance_kind: 'organization', instance_role: 'member' },
  ] as const;

  const connect = (context: typeof managers[number], needsSetup: boolean) => {
    api.getAuthSession.mockResolvedValue({
      ...context,
      authenticated: true,
      email: 'owner@example.com',
      capabilities: {
        ...OWNER_INSTANCE_CAPABILITIES,
        is_instance_owner: context.instance_role === 'owner',
        can_manage_access_members: context.instance_role === 'owner',
      },
      authorization_state: 'current',
    });
    api.getConfig.mockResolvedValue({
      mode: 'self_host',
      setup_state: { needs_setup: needsSetup },
    });
  };

  const renderSetupRoutes = (path: string) => render(
    <MemoryRouter initialEntries={[path]}>
      <AuthGuard>
        <Routes>
          <Route path="/" element={<div>workbench-home</div>} />
          <Route path="/setup" element={
            <Summary
              data={{ platforms: { enabled: [] } }}
              onNext={() => undefined}
              onBack={() => undefined}
              isFirst={false}
              isLast
            />
          } />
        </Routes>
      </AuthGuard>
    </MemoryRouter>,
  );

  it.each(managers)(
    'completes setup and returns home for $instance_kind $instance_role (remote: $remote)',
    async (context) => {
      connect(context, true);
      api.mutateConfig.mockImplementation(async () => {
        api.getConfig.mockResolvedValue({
          mode: 'self_host',
          setup_state: { needs_setup: false },
        });
        return { setup_completed: true, platforms: { enabled: [] } };
      });
      status.control.mockResolvedValue(undefined);
      const user = userEvent.setup();
      renderSetupRoutes('/');

      await user.click(await screen.findByRole('button', { name: 'summary.finishAndStart' }));

      expect(api.mutateConfig).toHaveBeenCalledWith(expect.arrayContaining([
        { kind: 'set', path: ['setup_completed'], value: true },
      ]));
      expect(status.control).toHaveBeenCalledWith('start');
      expect(await screen.findByText('workbench-home', {}, { timeout: 2_000 })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'summary.finishAndStart' })).toBeNull();
    },
  );

  it.each(managers)('keeps completed $instance_kind $instance_role at home (remote: $remote)', async (context) => {
    connect(context, false);
    renderSetupRoutes('/');
    expect(await screen.findByText('workbench-home')).toBeTruthy();
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  it.each(managers)('allows explicit setup for configured $instance_kind $instance_role (remote: $remote)', async (context) => {
    connect(context, false);
    renderSetupRoutes('/setup');
    expect(await screen.findByRole('button', { name: 'summary.finishAndStart' })).toBeTruthy();
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  it.each(['editor', 'viewer'])('does not force a remote %s to complete instance setup', async (role) => {
    api.getAuthSession.mockResolvedValue({
      remote: true,
      authenticated: true,
      instance_kind: 'organization',
      instance_role: role,
      authorization_state: 'current',
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    });
    renderSetupRoutes('/');
    expect(await screen.findByText('workbench-home')).toBeTruthy();
    expect(api.getConfig).not.toHaveBeenCalled();
  });

  it('keeps a revoked remote session out of setup', async () => {
    api.getAuthSession.mockResolvedValue({
      remote: true,
      authenticated: true,
      instance_kind: 'organization',
      authorization_state: 'revoked',
    });
    renderSetupRoutes('/setup');
    expect(await screen.findByText('remoteAuthorization.revoked.body')).toBeTruthy();
    expect(api.getConfig).not.toHaveBeenCalled();
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });
});

describe('AuthGuard during service startup and database migration', () => {
  const localOwner = {
    remote: false as const,
    instance_kind: 'personal' as const,
    instance_role: 'owner' as const,
    capabilities: OWNER_INSTANCE_CAPABILITIES,
  };
  const jsonRes = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

  const renderRoutes = () => render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        <Route path="/setup" element={<div>setup wizard</div>} />
        <Route path="/*" element={<AuthGuard><div>protected shell</div></AuthGuard>} />
      </Routes>
    </MemoryRouter>,
  );

  it('AUTH-SETUP-941 never routes a 503 database_migrating response to /setup and enters the shell once migration finishes', async () => {
    vi.useFakeTimers();
    let migrating = true;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') {
        return jsonRes(migrating ? { status: 'ok', phase: 'database_migrating' } : { status: 'ok' }, 200);
      }
      if (url === '/ready') {
        return migrating
          ? jsonRes({ schema_version: 1, product: 'avibe', ready: false, code: 'database_migrating' }, 503)
          : jsonRes({ schema_version: 1, product: 'avibe', ready: true }, 200);
      }
      return jsonRes({ state: migrating ? 'starting' : 'running' }, 200);
    });
    const migratingError = Object.assign(new Error('Database migrating'), { status: 503, code: 'database_migrating' });
    api.getAuthSession
      .mockRejectedValueOnce(migratingError)
      .mockRejectedValueOnce(migratingError)
      .mockResolvedValue(localOwner);
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: false } });

    renderRoutes();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByText('setup wizard')).toBeNull();
    expect(screen.getByRole('status')).toBeTruthy();
    expect(screen.getByText('common.databaseMigrating')).toBeTruthy();

    // Still migrating after 2 s: stays out of /setup.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(screen.queryByText('setup wizard')).toBeNull();
    expect(screen.getByText('common.databaseMigrating')).toBeTruthy();

    // Migration finishes -> automatically re-checks and mounts the protected shell.
    migrating = false;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('protected shell')).toBeTruthy();
    expect(screen.queryByText('setup wizard')).toBeNull();
    fetchSpy.mockRestore();
  });

  it('AUTH-SETUP-941 keeps a generic 503/network failure out of /setup when GET /health reports phase=database_migrating and rechecks when phase clears even if /ready is 401', async () => {
    vi.useFakeTimers();
    let migrating = true;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') {
        return jsonRes(migrating ? { status: 'ok', phase: 'database_migrating' } : { status: 'ok' }, 200);
      }
      return jsonRes({ error: 'unauthorized' }, 401);
    });
    const generic503 = Object.assign(new Error('Service Unavailable'), { status: 503 });
    api.getAuthSession
      .mockRejectedValueOnce(generic503)
      .mockRejectedValueOnce(generic503)
      .mockResolvedValue(localOwner);
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: false } });

    renderRoutes();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('common.databaseMigrating')).toBeTruthy();
    expect(screen.queryByText('setup wizard')).toBeNull();

    // Once /health clears phase (while /ready and /status still return 401), AuthGuard re-runs.
    migrating = false;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('protected shell')).toBeTruthy();
    expect(screen.queryByText('setup wizard')).toBeNull();
    fetchSpy.mockRestore();
  });

  it('AUTH-SETUP-941 still routes a truly unconfigured instance (setup_state.needs_setup=true) to /setup', async () => {
    api.getAuthSession.mockResolvedValue(localOwner);
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: true } });

    renderRoutes();
    expect(await screen.findByText('setup wizard')).toBeTruthy();
  });

  it('caps the service-starting gate at 2 minutes and falls back when startup stays stuck', async () => {
    vi.useFakeTimers();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonRes({ status: 'ok' }, 200);
      if (url === '/ready') return jsonRes({ schema_version: 1, product: 'avibe', ready: false, code: 'service_starting' }, 503);
      return jsonRes({ state: 'starting' }, 200);
    });
    const starting503 = Object.assign(new Error('Service starting'), { status: 503, code: 'service_starting' });
    api.getAuthSession.mockRejectedValue(starting503);

    renderRoutes();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    // Held on the silent starting gate (not /setup and no migrating sentence).
    expect(screen.queryByText('setup wizard')).toBeNull();
    expect(screen.queryByText('common.databaseMigrating')).toBeNull();

    // Still held before 2 minutes.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(118_000);
    });
    expect(screen.queryByText('setup wizard')).toBeNull();

    // At 2 minutes: falls back to existing AuthGuard behavior instead of holding forever.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('setup wizard')).toBeTruthy();
    fetchSpy.mockRestore();
  });

  it('caps the service-migrating gate at 30 minutes and falls back when a migration hangs', async () => {
    vi.useFakeTimers();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonRes({ status: 'ok', phase: 'database_migrating' }, 200);
      if (url === '/ready') return jsonRes({ schema_version: 1, product: 'avibe', ready: false, code: 'database_migrating' }, 503);
      return jsonRes({ state: 'starting' }, 200);
    });
    const migrating503 = Object.assign(new Error('Database migrating'), { status: 503, code: 'database_migrating' });
    api.getAuthSession.mockRejectedValue(migrating503);

    renderRoutes();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('common.databaseMigrating')).toBeTruthy();
    expect(screen.queryByText('setup wizard')).toBeNull();

    // Still held right before 30 minutes.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30 * 60_000 - 2_000);
    });
    expect(screen.getByText('common.databaseMigrating')).toBeTruthy();
    expect(screen.queryByText('setup wizard')).toBeNull();

    // At 30 minutes: exits the migrating gate and falls back.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('setup wizard')).toBeTruthy();
    fetchSpy.mockRestore();
  });

  it('surfaces HTTP 503 remote_access_credentials_corrupt from /api/session directly to AccessBlocked', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const blocked503 = new ApiError(
      'Request failed: /api/session (503)',
      503,
      'remote_access_credentials_corrupt',
    );
    api.getAuthSession.mockRejectedValue(blocked503);

    renderRoutes();

    expect(await screen.findByText('accessBlocked.remoteCredentialsCorrupt.title')).toBeTruthy();
    expect(screen.queryByText('remoteLogin.action')).toBeNull();
  });
});

describe('AuthGuard topicList copy readiness', () => {
  it('waits for the topicList overlay before rendering the shell on cold start, and skips loading when off', async () => {
    const ownerSession = {
      remote: false as const,
      instance_kind: 'personal' as const,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
    };
    let finishPreload!: (ok: boolean) => void;
    const preloadSpy = vi.spyOn(topicListCopy, 'preloadTopicListCopy').mockImplementation(
      () => new Promise<boolean>((resolve) => { finishPreload = resolve; }),
    );
    const applySpy = vi.spyOn(topicListCopy, 'applyTopicListCopySync').mockImplementation(() => undefined);

    api.getAuthSession.mockResolvedValue({ ...ownerSession, topic_list: true });
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: false } });

    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard>
          <CapabilityProbe />
        </AuthGuard>
      </MemoryRouter>,
    );

    await waitFor(() => expect(preloadSpy).toHaveBeenCalledTimes(1));
    // Still behind BootSkeleton while the overlay chunk is in flight — never paints old words first.
    expect(screen.queryByText('owner-shell')).toBeNull();
    expect(applySpy).not.toHaveBeenCalled();

    await act(async () => {
      finishPreload(true);
    });

    expect(await screen.findByText('owner-shell')).toBeTruthy();
    expect(applySpy).toHaveBeenCalledWith(true);

    // Switch off: never preloads the overlay chunk.
    preloadSpy.mockClear();
    applySpy.mockClear();
    cleanup();
    window.localStorage.clear();
    api.getAuthSession.mockResolvedValue(ownerSession);

    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard>
          <CapabilityProbe />
        </AuthGuard>
      </MemoryRouter>,
    );

    expect(await screen.findByText('owner-shell')).toBeTruthy();
    expect(preloadSpy).not.toHaveBeenCalled();

    preloadSpy.mockRestore();
    applySpy.mockRestore();
  });

  it('keeps a replayed shell provisional until the topicList overlay preload settles', async () => {
    const ownerSession = {
      remote: false as const,
      instance_kind: 'personal' as const,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
    };
    // Boot record predates topic_list being enabled.
    recordBootSession(ownerSession);

    const ProvisionalProbe = () => {
      const { provisional } = useInstanceAuthorization();
      const on = useTopicListEnabled();
      return <div data-testid="replay-probe">{`${provisional ? 'provisional' : 'confirmed'}:${on ? 'on' : 'off'}`}</div>;
    };

    let finishPreload!: (ok: boolean) => void;
    const preloadSpy = vi.spyOn(topicListCopy, 'preloadTopicListCopy').mockImplementation(
      () => new Promise<boolean>((resolve) => { finishPreload = resolve; }),
    );
    const applySpy = vi.spyOn(topicListCopy, 'applyTopicListCopySync').mockImplementation(() => undefined);

    api.getAuthSession.mockResolvedValue({ ...ownerSession, topic_list: true });
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: false } });

    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard>
          <ProvisionalProbe />
        </AuthGuard>
      </MemoryRouter>,
    );

    await waitFor(() => expect(preloadSpy).toHaveBeenCalledTimes(1));
    // While the overlay preload is pending, the replayed shell must stay provisional
    // rather than declaring old replayed capabilities confirmed prematurely.
    expect(screen.getByTestId('replay-probe').textContent).toBe('provisional:off');
    expect(applySpy).not.toHaveBeenCalled();

    await act(async () => { finishPreload(true); });
    await waitFor(() => expect(screen.getByTestId('replay-probe').textContent).toBe('confirmed:on'));
    expect(applySpy).toHaveBeenCalledWith(true);

    preloadSpy.mockRestore();
    applySpy.mockRestore();
  });

  it('flips list and words together in one commit in both directions on live experiments.changed without remounting', async () => {
    const ownerSession = {
      remote: false as const,
      instance_kind: 'personal' as const,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
    };
    if (!i18n.isInitialized) {
      await i18n.init({
        lng: 'zh',
        fallbackLng: false,
        resources: { zh: { translation: zhCatalog } },
      });
    } else {
      i18n.addResourceBundle('zh', 'translation', zhCatalog, true, true);
      await i18n.changeLanguage('zh');
    }
    topicListCopy.applyTopicListCopySync(false);

    let mounts = 0;
    const commits: Array<[boolean, string]> = [];
    const LiveProbe = () => {
      const on = useTopicListEnabled();
      const [, bump] = useState(0);
      useEffect(() => {
        const onLanguageChanged = () => bump((count) => count + 1);
        i18n.on('languageChanged', onLanguageChanged);
        return () => { i18n.off('languageChanged', onLanguageChanged); };
      }, []);
      const word = i18n.t('workbench.nav.newChat');
      commits.push([on, word]);
      useEffect(() => { mounts += 1; }, []);
      return <div data-testid="live-topic-list">{`${on ? 'on' : 'off'}:${word}`}</div>;
    };

    let releasePreload!: () => void;
    const realPreload = topicListCopy.preloadTopicListCopy;
    const preloadSpy = vi.spyOn(topicListCopy, 'preloadTopicListCopy').mockImplementation(
      () => new Promise<boolean>((resolve) => {
        releasePreload = () => { void realPreload().then(resolve); };
      }),
    );

    api.getAuthSession.mockResolvedValue(ownerSession);
    api.getConfig.mockResolvedValue({ mode: 'v2', setup_state: { needs_setup: false } });

    render(
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard>
          <LiveProbe />
        </AuthGuard>
      </MemoryRouter>,
    );

    expect((await screen.findByTestId('live-topic-list')).textContent).toBe(`off:${zhCatalog.workbench.nav.newChat}`);
    // Wait for passive effects so AuthGuard's guardStatusRef has committed 'ready' before the event.
    await waitFor(() => expect(mounts).toBe(1));
    expect(preloadSpy).not.toHaveBeenCalled();

    // Turn on live: stays off + old word while overlay preloads, then flips both in one commit.
    api.getAuthSession.mockResolvedValue({ ...ownerSession, topic_list: true });
    act(() => { announceExperimentsChanged(); });

    await waitFor(() => expect(preloadSpy).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId('live-topic-list').textContent).toBe(`off:${zhCatalog.workbench.nav.newChat}`);

    await act(async () => { releasePreload(); });
    await waitFor(() => expect(screen.getByTestId('live-topic-list').textContent).toBe(`on:${topicListZhCatalog.workbench.nav.newChat}`));
    expect(mounts).toBe(1);

    // Turn back off live: flips both off in one commit without remounting.
    api.getAuthSession.mockResolvedValue({ ...ownerSession, topic_list: false });
    act(() => { announceExperimentsChanged(); });

    await waitFor(() => expect(screen.getByTestId('live-topic-list').textContent).toBe(`off:${zhCatalog.workbench.nav.newChat}`));
    expect(mounts).toBe(1);

    // Zero render commits may ever hold a mixed pair (list on with old word, or list off with new word).
    for (const [on, word] of commits) {
      expect(word).toBe(on ? topicListZhCatalog.workbench.nav.newChat : zhCatalog.workbench.nav.newChat);
    }

    topicListCopy.applyTopicListCopySync(false);
    preloadSpy.mockRestore();
  });
});
