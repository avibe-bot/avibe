/* @vitest-environment jsdom */

// Stream-gap catch-up for experimental flags (`revise_latest` and `topic_list`):
// when a page slept through an `experiments.changed` broadcast, reconnecting
// reads `/api/session` quietly for both local and remote readers and announces
// once iff either flag changed from the last authoritative `/api/session` read,
// turning the mounted shell over in place without remounting or losing input.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useEffect, useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiFetch, status } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  status: { control: vi.fn() },
}));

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

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readyState = 1;
  onerror: ((event: Event) => void) | null = null;
  private readonly listeners = new Map<string, Set<(event: MessageEvent) => void>>();

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    const bucket = this.listeners.get(type) ?? new Set();
    bucket.add(listener);
    this.listeners.set(type, bucket);
  }

  removeEventListener(type: string, listener: (event: MessageEvent) => void): void {
    this.listeners.get(type)?.delete(listener);
  }

  close(): void {
    this.readyState = 2;
  }

  emit(type: string, data: unknown): void {
    const event = { data: JSON.stringify(data) } as MessageEvent;
    for (const listener of [...(this.listeners.get(type) ?? [])]) listener(event);
  }
}

vi.mock('../workbenchEventSource', () => ({
  createWorkbenchEventSource: (url: string) => new FakeEventSource(url),
}));
vi.mock('../apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../apiFetch')>()),
  apiFetch,
  recoverRemoteAuthFromSessionProbe: vi.fn(),
}));
vi.mock('@/context/StatusContext', () => ({ useStatus: () => status }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { AuthGuard } from '@/App';
import { ApiProvider, useApi } from '@/context/ApiContext';
import { EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { useReviseLatestEnabled } from '@/lib/useReviseLatestEnabled';

const json = (body: unknown, statusCode = 200) =>
  new Response(JSON.stringify(body), {
    status: statusCode,
    headers: { 'Content-Type': 'application/json' },
  });

const localSession = (flags: { revise_latest?: boolean; topic_list?: boolean } = {}) => ({
  remote: false as const,
  instance_kind: 'personal' as const,
  instance_role: 'owner' as const,
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  author_id: 'local',
  ...flags,
});

const remoteSession = (flags: { revise_latest?: boolean; topic_list?: boolean } = {}) => ({
  remote: true as const,
  authenticated: true as const,
  email: 'owner@example.com',
  instance_kind: 'personal' as const,
  instance_role: 'owner' as const,
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  authorization_state: 'current' as const,
  author_id: 'remote:owner',
  session_expires_at: 1_900_000_000,
  access_digest: 'digest-1',
  ...flags,
});

function listenAnnouncements() {
  let count = 0;
  const listener = () => { count += 1; };
  window.addEventListener(EXPERIMENTS_CHANGED_EVENT, listener);
  return {
    count: () => count,
    stop: () => window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, listener),
  };
}

function mountLiveApp(mountCounter: { count: number }) {
  const Shell = () => {
    const api = useApi();
    const reviseLatest = useReviseLatestEnabled();
    const topicList = useTopicListEnabled();
    const [draft, setDraft] = useState('');
    useEffect(() => {
      mountCounter.count += 1;
      return api.connectWorkbenchEvents({});
    }, [api]);
    return (
      <div>
        <div data-testid="revise">{reviseLatest ? 'on' : 'off'}</div>
        <div data-testid="topics">{topicList ? 'on' : 'off'}</div>
        <input
          aria-label="Draft"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
        />
      </div>
    );
  };
  return render(
    <ApiProvider>
      <MemoryRouter initialEntries={['/']}>
        <AuthGuard>
          <Shell />
        </AuthGuard>
      </MemoryRouter>
    </ApiProvider>,
  );
}

beforeEach(() => {
  FakeEventSource.instances = [];
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  window.localStorage.clear();
});

describe('workbenchEvents stream-gap catch-up for experiments', () => {
  it.each([
    {
      name: 'remote reader catches revise_latest after a stream gap',
      makeSession: remoteSession,
      changedFlags: { revise_latest: true },
      testId: 'revise',
    },
    {
      name: 'remote reader catches topic_list after a stream gap',
      makeSession: remoteSession,
      changedFlags: { topic_list: true },
      testId: 'topics',
    },
    {
      name: 'local reader catches revise_latest after a stream gap',
      makeSession: localSession,
      changedFlags: { revise_latest: true },
      testId: 'revise',
    },
    {
      name: 'local reader catches topic_list after a stream gap',
      makeSession: localSession,
      changedFlags: { topic_list: true },
      testId: 'topics',
    },
  ])('$name without remounting the shell or losing typed input', async ({
    makeSession, changedFlags, testId,
  }) => {
    let currentSession: unknown = makeSession();
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/session') return json(currentSession);
      if (path === '/api/config') return json({ mode: 'self_host', setup_state: { needs_setup: false } });
      if (path === '/api/asr/status') return json({ consent: 'granted' });
      return json({ ok: true });
    });

    const announcements = listenAnnouncements();
    const mounts = { count: 0 };
    try {
      mountLiveApp(mounts);
      expect((await screen.findByTestId(testId)).textContent).toBe('off');
      await waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
      expect(mounts.count).toBe(1);

      const input = screen.getByLabelText('Draft') as HTMLInputElement;
      fireEvent.change(input, { target: { value: 'unsent note across sleep' } });

      // Switch flipped elsewhere while this page was asleep; stream reconnects without experiments.changed.
      currentSession = makeSession(changedFlags);
      act(() => {
        FakeEventSource.instances[0].emit('connected', { sub_id: 1, source: 'controller' });
      });

      await waitFor(() => expect(screen.getByTestId(testId).textContent).toBe('on'));
      expect(announcements.count()).toBe(1);
      expect(mounts.count).toBe(1);
      expect((screen.getByLabelText('Draft') as HTMLInputElement).value).toBe('unsent note across sleep');
    } finally {
      announcements.stop();
    }
  });

  it('announces nothing before any authoritative /api/session read, when flags are unchanged, or when the quiet read fails', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/session') return json(localSession({ revise_latest: true, topic_list: true }));
      if (path === '/api/asr/status') return json({ consent: 'granted' });
      return json({ ok: true });
    });

    const announcements = listenAnnouncements();
    try {
      // No non-quiet /api/session read yet: stream gap stays silent.
      const BareSubscriber = () => {
        const api = useApi();
        useEffect(() => api.connectWorkbenchEvents({}), [api]);
        return null;
      };
      render(
        <ApiProvider>
          <BareSubscriber />
        </ApiProvider>,
      );
      await waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
      act(() => {
        FakeEventSource.instances[0].emit('connected', { sub_id: 1, source: 'controller' });
      });
      await Promise.resolve();
      expect(announcements.count()).toBe(0);

      cleanup();
      FakeEventSource.instances = [];
      apiFetch.mockReset();

      let failSession = false;
      apiFetch.mockImplementation(async (path: string) => {
        if (path === '/api/session') {
          return failSession ? json({ code: 'unavailable' }, 503) : json(localSession());
        }
        if (path === '/api/config') return json({ mode: 'self_host', setup_state: { needs_setup: false } });
        if (path === '/api/asr/status') return json({ consent: 'granted' });
        return json({ ok: true });
      });

      mountLiveApp({ count: 0 });
      expect((await screen.findByTestId('revise')).textContent).toBe('off');
      await waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));

      const sessionCallsBeforeGap = apiFetch.mock.calls.filter(([p]) => p === '/api/session').length;
      act(() => {
        FakeEventSource.instances[0].emit('connected', { sub_id: 1, source: 'controller' });
      });
      await waitFor(() => {
        expect(apiFetch.mock.calls.filter(([p]) => p === '/api/session').length).toBeGreaterThan(sessionCallsBeforeGap);
      });
      expect(announcements.count()).toBe(0);

      // Failed quiet read during a gap also stays silent.
      failSession = true;
      const callsBeforeFailedGap = apiFetch.mock.calls.filter(([p]) => p === '/api/session').length;
      act(() => {
        FakeEventSource.instances[0].emit('connected', { sub_id: 2, source: 'controller' });
      });
      await waitFor(() => {
        expect(apiFetch.mock.calls.filter(([p]) => p === '/api/session').length).toBeGreaterThan(callsBeforeFailedGap);
      });
      expect(announcements.count()).toBe(0);
    } finally {
      announcements.stop();
    }
  });

  it('announces at most once per gap while the old value is shown, and stops once the page catches up', async () => {
    let currentSession: unknown = localSession();
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/session') return json(currentSession);
      if (path === '/api/config') return json({ mode: 'self_host', setup_state: { needs_setup: false } });
      if (path === '/api/asr/status') return json({ consent: 'granted' });
      return json({ ok: true });
    });

    const announcements = listenAnnouncements();
    const mounts = { count: 0 };
    try {
      mountLiveApp(mounts);
      expect((await screen.findByTestId('revise')).textContent).toBe('off');
      await waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));

      // Switch turns on elsewhere, then two reconnect gaps happen back-to-back while the page still shows off.
      currentSession = localSession({ revise_latest: true });
      act(() => {
        FakeEventSource.instances[0].emit('connected', { sub_id: 1, source: 'controller' });
        FakeEventSource.instances[0].emit('connected', { sub_id: 2, source: 'controller' });
      });

      await waitFor(() => expect(screen.getByTestId('revise').textContent).toBe('on'));
      expect(announcements.count()).toBeGreaterThanOrEqual(1);
      expect(announcements.count()).toBeLessThanOrEqual(2);
      expect(mounts.count).toBe(1);

      // Once the page shows the new value, another gap announces nothing.
      const settledCount = announcements.count();
      const sessionCallsBeforeThirdGap = apiFetch.mock.calls.filter(([p]) => p === '/api/session').length;
      act(() => {
        FakeEventSource.instances[0].emit('connected', { sub_id: 3, source: 'controller' });
      });
      await waitFor(() => {
        expect(apiFetch.mock.calls.filter(([p]) => p === '/api/session').length).toBeGreaterThan(sessionCallsBeforeThirdGap);
      });
      expect(announcements.count()).toBe(settledCount);
    } finally {
      announcements.stop();
    }
  });

  it('still turns the page over after another reader (account menu / Terminal) read the new session value', async () => {
    let currentSession: unknown = localSession();
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/session') return json(currentSession);
      if (path === '/api/config') return json({ mode: 'self_host', setup_state: { needs_setup: false } });
      if (path === '/api/asr/status') return json({ consent: 'granted' });
      return json({ ok: true });
    });

    let exposedApi: ReturnType<typeof useApi> | null = null;
    const Probe = () => {
      const api = useApi();
      const reviseLatest = useReviseLatestEnabled();
      useEffect(() => {
        exposedApi = api;
        return api.connectWorkbenchEvents({});
      }, [api]);
      return <div data-testid="revise">{reviseLatest ? 'on' : 'off'}</div>;
    };

    render(
      <ApiProvider>
        <MemoryRouter initialEntries={['/']}>
          <AuthGuard>
            <Probe />
          </AuthGuard>
        </MemoryRouter>
      </ApiProvider>,
    );

    expect((await screen.findByTestId('revise')).textContent).toBe('off');
    await waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));

    // Switch turns ON; another consumer calls getAuthSession() directly without updating AuthGuard's shell.
    currentSession = localSession({ revise_latest: true });
    await act(async () => {
      await exposedApi!.getAuthSession();
    });
    expect(screen.getByTestId('revise').textContent).toBe('off');

    // The next stream gap compares against what the page actually shows (off) and turns the page over.
    act(() => {
      FakeEventSource.instances[0].emit('connected', { sub_id: 1, source: 'controller' });
    });
    await waitFor(() => expect(screen.getByTestId('revise').textContent).toBe('on'));
  });

  it('still turns the page over when a non-quiet read starts and lands while a gap read is in flight', async () => {
    let currentSession: unknown = localSession();
    let deferNextSession = false;
    let resolveDeferredGapRead!: (res: Response) => void;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/session') {
        if (deferNextSession) {
          deferNextSession = false;
          return new Promise<Response>((resolve) => {
            resolveDeferredGapRead = resolve;
          });
        }
        return json(currentSession);
      }
      if (path === '/api/config') return json({ mode: 'self_host', setup_state: { needs_setup: false } });
      if (path === '/api/asr/status') return json({ consent: 'granted' });
      return json({ ok: true });
    });

    let exposedApi: ReturnType<typeof useApi> | null = null;
    const Probe = () => {
      const api = useApi();
      const reviseLatest = useReviseLatestEnabled();
      useEffect(() => {
        exposedApi = api;
        return api.connectWorkbenchEvents({});
      }, [api]);
      return <div data-testid="revise">{reviseLatest ? 'on' : 'off'}</div>;
    };

    render(
      <ApiProvider>
        <MemoryRouter initialEntries={['/']}>
          <AuthGuard>
            <Probe />
          </AuthGuard>
        </MemoryRouter>
      </ApiProvider>,
    );

    expect((await screen.findByTestId('revise')).textContent).toBe('off');
    await waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));

    // Switch turns ON; a gap read starts and stays in flight while a non-quiet read starts and lands.
    currentSession = localSession({ revise_latest: true });
    deferNextSession = true;
    act(() => {
      FakeEventSource.instances[0].emit('connected', { sub_id: 1, source: 'controller' });
    });
    await waitFor(() => expect(resolveDeferredGapRead).toBeTypeOf('function'));

    await act(async () => {
      await exposedApi!.getAuthSession();
    });
    expect(screen.getByTestId('revise').textContent).toBe('off');

    // Now the in-flight gap read lands and turns the page over.
    await act(async () => {
      resolveDeferredGapRead(json(localSession({ revise_latest: true })));
    });
    await waitFor(() => expect(screen.getByTestId('revise').textContent).toBe('on'));
  });
});
