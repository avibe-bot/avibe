/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { apiFetch } from '@/lib/apiFetch';
import { forgetDeviceLinkAttempts, reprobeDeviceChannelOnStreamReconnect } from '@/lib/deviceLink';
import { healthRequestView, type HealthRequest } from '@/lib/healthRequests';
import HealthLandingPage, { HealthRequestCard, HealthRequestCardView } from './HealthRequest';

const baseRequest: HealthRequest = {
  id: 'mreq_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  operation: 'health.connect',
  state: 'queued',
  created_at: '2026-11-18T05:00:00Z',
  expires_at: '2026-11-19T05:00:00Z',
  requires_user: true,
  metrics: ['steps', 'activity', 'workouts', 'sleep'],
  error: null,
};

const i18n = createInstance();
await i18n.init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const mount = (node: React.ReactNode, initialPath = `/mobile/health/${baseRequest.id}`) => render(
  <I18nextProvider i18n={i18n}>
    <MemoryRouter initialEntries={[initialPath]}>{node}</MemoryRouter>
  </I18nextProvider>,
);

const landing = <Routes><Route path="/mobile/health/:requestId" element={<HealthLandingPage />} /></Routes>;

function installIosBridge() {
  const call = vi.fn().mockResolvedValue({ state: 'connected' });
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform: 'ios',
      shellVersion: '3.2.11 (100)',
      capabilities: { health: 2, device: 1, deviceLink: 1 },
      call,
      on: vi.fn(() => () => undefined),
    },
  });
  return call;
}

describe('HealthRequestCard and HealthLandingPage · device channel flip gate', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(async () => {
    await i18n.changeLanguage('en');
    document.cookie = 'vibe_csrf_token=synthetic-csrf; path=/';
    forgetDeviceLinkAttempts();
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    cleanup();
    forgetDeviceLinkAttempts();
    Reflect.deleteProperty(window, 'avibeNative');
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it.each([
    ['v1 (device_channel: 1)', () => Response.json({ current: '3.2.11', device_channel: 1 }), en.health.note.retired],
    ['switched not ready (device_channel: 0)', () => Response.json({ current: '3.2.11', device_channel: 0 }), en.health.loadError],
    ['503 indeterminate', () => Response.json({ error: 'down' }, { status: 503 }), en.health.loadError],
  ])('keeps HealthRequestCard visible and completely inert on %s (both writable and readOnly)', async (_label, makeVersion, expectedNote) => {
    vi.useFakeTimers();
    const call = installIosBridge();
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') return makeVersion();
      throw new Error(`unexpected legacy route: ${url}`);
    });

    const view = mount(
      <>
        <HealthRequestCard request={baseRequest} />
        <HealthRequestCard request={{ ...baseRequest, id: 'mreq_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' }} readOnly />
      </>,
    );
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });

    // Coalesced single /api/version call on open (bounded retries on indeterminate never touch legacy Health routes).
    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version').length).toBeGreaterThanOrEqual(1);
    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version').length).toBeLessThanOrEqual(4);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    expect(call).not.toHaveBeenCalled();

    // Historical record stays visible with title, metrics, and neutral note; no authorize/retry button.
    expect(screen.getAllByText(en.health.title.connect)).toHaveLength(2);
    expect(screen.getAllByText('Steps, Activity, Workouts, Sleep')).toHaveLength(2);
    expect(screen.getAllByText(expectedNote)).toHaveLength(2);
    expect(screen.queryByRole('button')).toBeNull();
    view.unmount();
  });

  it('renders master’s exact first frame while /api/version is pending, with no live read and disabled action', async () => {
    const call = installIosBridge();
    let resolveVersion!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      if (url === '/api/version') return new Promise<Response>((resolve) => { resolveVersion = resolve; });
      throw new Error(`unexpected legacy route while pending: ${url}`);
    });

    const pendingView = mount(<HealthRequestCard request={baseRequest} />);
    const referenceView = mount(
      <HealthRequestCardView
        state={healthRequestView(baseRequest)}
        operation={baseRequest.operation}
        metrics={baseRequest.metrics}
        minimumHealthVersion={baseRequest.minimum_health_version}
        readOnly
      />,
    );

    expect(pendingView.container.innerHTML).toBe(referenceView.container.innerHTML);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    expect(call).not.toHaveBeenCalled();

    await waitFor(() => expect(resolveVersion).toBeTypeOf('function'));
    resolveVersion(Response.json({ current: '3.2.11', device_channel: 1 }));
    await waitFor(() => expect(pendingView.getByText(en.health.note.retired)).toBeTruthy());
    pendingView.unmount();
    referenceView.unmount();
  });

  it('recovers a HealthRequestCard from initial 503 to live legacy without reactivation', async () => {
    vi.useFakeTimers();
    installIosBridge();
    const recoveringReq: HealthRequest = { ...baseRequest, id: 'mreq_dddddddddddddddddddddddddddddddd' };
    let versionCalls = 0;
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') {
        versionCalls += 1;
        return versionCalls === 1
          ? Response.json({ error: 'down' }, { status: 503 })
          : Response.json({ current: '3.2.10' });
      }
      if (url === `/api/mobile/requests/${recoveringReq.id}`) return Response.json(recoveringReq);
      throw new Error(`unexpected ${url}`);
    });

    mount(<HealthRequestCard request={recoveringReq} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(versionCalls).toBe(1);
    expect(screen.getByText(en.health.loadError)).toBeTruthy();
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);

    // Bounded 2 s backoff re-probes without reactivation and activates the live card.
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(versionCalls).toBe(2);
    expect(fetchMock.mock.calls.filter(([u]) => u === `/api/mobile/requests/${recoveringReq.id}`)).toHaveLength(1);
    const button = screen.getByRole('button', { name: en.health.authorize }) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
  });

  it('switches a live legacy HealthRequestCard to inert after stream reconnect sees device_channel: 1, stopping all further polls', async () => {
    vi.useFakeTimers();
    installIosBridge();
    const liveReq: HealthRequest = { ...baseRequest, id: 'mreq_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee' };
    let switched = false;
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') {
        return switched
          ? Response.json({ current: '3.2.11', device_channel: 1 })
          : Response.json({ current: '3.2.10' });
      }
      if (url === `/api/mobile/requests/${liveReq.id}`) return Response.json(liveReq);
      throw new Error(`unexpected ${url}`);
    });

    mount(<HealthRequestCard request={liveReq} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const readsBeforeSwitch = fetchMock.mock.calls.filter(([u]) => u === `/api/mobile/requests/${liveReq.id}`).length;
    expect(readsBeforeSwitch).toBe(1);
    expect(screen.getByRole('button', { name: en.health.authorize })).toBeTruthy();

    // Instance restarts in place as switched v1; stream reconnect re-probes and pins v1.
    switched = true;
    await act(async () => {
      await reprobeDeviceChannelOnStreamReconnect(apiFetch);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(screen.getByText(en.health.note.retired)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();

    // Polling timer was torn down: zero further /api/mobile/requests calls over 60 s.
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetchMock.mock.calls.filter(([u]) => u === `/api/mobile/requests/${liveReq.id}`)).toHaveLength(readsBeforeSwitch);
  });

  it('keeps legacy Health card mounted and landing pairing un-aborted on 503 reactivation/reconnect, and goes inert on device_channel: 0', async () => {
    vi.useFakeTimers();
    const call = installIosBridge();
    const cardReq: HealthRequest = { ...baseRequest, id: 'mreq_11111111111111111111111111111111' };
    const landingReq: HealthRequest = { ...baseRequest, id: 'mreq_22222222222222222222222222222222' };
    let versionMode: 'legacy' | '503' | 'switched0' = 'legacy';
    let resolvePairing!: (res: Response) => void;
    let pairingAborted = false;

    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      if (url === '/api/version') {
        if (versionMode === '503') return Promise.resolve(Response.json({ error: 'down' }, { status: 503 }));
        if (versionMode === 'switched0') return Promise.resolve(Response.json({ current: '3.2.11', device_channel: 0 }));
        return Promise.resolve(Response.json({ current: '3.2.10' }));
      }
      if (url === `/api/mobile/requests/${cardReq.id}`) return Promise.resolve(Response.json(cardReq));
      if (url === `/api/mobile/requests/${landingReq.id}`) return Promise.resolve(Response.json(landingReq));
      if (url === '/api/mobile/pairings') {
        return new Promise<Response>((resolve) => {
          init?.signal?.addEventListener('abort', () => { pairingAborted = true; }, { once: true });
          resolvePairing = resolve;
        });
      }
      throw new Error(`unexpected ${url}`);
    });

    const view = mount(
      <>
        <HealthRequestCard request={cardReq} />
        <Routes><Route path="/mobile/health/:requestId" element={<HealthLandingPage />} /></Routes>
      </>,
      `/mobile/health/${landingReq.id}`,
    );
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const buttons = screen.getAllByRole('button', { name: en.health.authorize }) as HTMLButtonElement[];
    expect(buttons).toHaveLength(2);
    expect(buttons[0].disabled).toBe(false);
    expect(buttons[1].disabled).toBe(false);

    // Start pairing on the landing page; keep /api/mobile/pairings in flight.
    fireEvent.click(buttons[1]);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(resolvePairing).toBeTypeOf('function');

    // Transient 503 on both page reactivation and stream reconnect keeps legacy mounted and pairing un-aborted.
    versionMode = '503';
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    await act(async () => {
      Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await reprobeDeviceChannelOnStreamReconnect(apiFetch);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(pairingAborted).toBe(false);
    expect(screen.queryByText(en.health.loadError)).toBeNull();
    expect(screen.getAllByRole('button').length).toBeGreaterThanOrEqual(1);

    // Pairing resolves and dispatches native health.connect cleanly.
    resolvePairing(Response.json({ pairing_code: 'keep-alive-code' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(call).toHaveBeenCalledWith('health.connect', { requestId: landingReq.id, pairingCode: 'keep-alive-code' });

    // A fresh device_channel: 0 answer on reconnect switches both to indeterminate/inert.
    versionMode = 'switched0';
    const mobileCallsBeforeSwitch = fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/')).length;
    await act(async () => {
      await reprobeDeviceChannelOnStreamReconnect(apiFetch);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getAllByText(en.health.loadError)).toHaveLength(2);
    expect(screen.queryByRole('button')).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(mobileCallsBeforeSwitch);
    view.unmount();
  });

  it('preserves an observed terminal Health result on cutover to v1 instead of replacing it with retired copy', async () => {
    vi.useFakeTimers();
    installIosBridge();
    const observedReq: HealthRequest = { ...baseRequest, id: 'mreq_33333333333333333333333333333333' };
    let switched = false;
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') {
        return switched
          ? Response.json({ current: '3.2.11', device_channel: 1 })
          : Response.json({ current: '3.2.10' });
      }
      if (url === `/api/mobile/requests/${observedReq.id}`) {
        return Response.json({ ...observedReq, state: 'succeeded' });
      }
      throw new Error(`unexpected ${url}`);
    });

    mount(<HealthRequestCard request={observedReq} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(en.health.status.succeeded)).toBeTruthy();
    expect(screen.getByText(en.health.note.succeeded)).toBeTruthy();

    // Instance switches in place to v1; card keeps the observed succeeded status without polling.
    switched = true;
    await act(async () => {
      await reprobeDeviceChannelOnStreamReconnect(apiFetch);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText(en.health.status.succeeded)).toBeTruthy();
    expect(screen.getByText(en.health.note.succeeded)).toBeTruthy();
    expect(screen.queryByText(en.health.note.retired)).toBeNull();
    expect(fetchMock.mock.calls.filter(([u]) => u === `/api/mobile/requests/${observedReq.id}`)).toHaveLength(1);
  });

  it('preserves already-terminal saved metadata on HealthRequestCard without polling on v1', async () => {
    installIosBridge();
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') return Response.json({ current: '3.2.11', device_channel: 1 });
      throw new Error(`unexpected legacy route: ${url}`);
    });

    mount(<HealthRequestCard request={{ ...baseRequest, state: 'succeeded' }} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    expect(screen.getByText(en.health.status.succeeded)).toBeTruthy();
    expect(screen.getByText(en.health.note.succeeded)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
  });

  it.each([
    ['en', en.health.landing.retiredTitle, en.health.landing.retiredBody, en.health.landing.openConversations],
    ['zh', zh.health.landing.retiredTitle, zh.health.landing.retiredBody, zh.health.landing.openConversations],
  ] as const)('makes HealthLandingPage (/mobile/health/:requestId) inert on v1 (%s)', async (lang, title, body, linkLabel) => {
    vi.useFakeTimers();
    await i18n.changeLanguage(lang);
    const call = installIosBridge();
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') return Response.json({ current: '3.2.11', device_channel: 1 });
      throw new Error(`unexpected legacy route: ${url}`);
    });

    mount(landing);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });

    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    expect(call).not.toHaveBeenCalled();

    expect(screen.getByRole('heading', { name: title })).toBeTruthy();
    expect(screen.getByText(body)).toBeTruthy();
    const link = screen.getByRole('link', { name: linkLabel });
    expect(link.getAttribute('href')).toBe('/inbox');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it.each([
    ['device_channel: 0', () => Response.json({ current: '3.2.11', device_channel: 0 })],
    ['503 indeterminate', () => Response.json({ error: 'down' }, { status: 503 })],
  ])('makes HealthLandingPage inert on %s in a browser (no native bridge)', async (_label, makeVersion) => {
    vi.useFakeTimers();
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') return makeVersion();
      throw new Error(`unexpected legacy route: ${url}`);
    });

    mount(landing);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });

    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version').length).toBeGreaterThanOrEqual(1);
    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version').length).toBeLessThanOrEqual(4);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    expect(screen.getByText(en.health.loadError)).toBeTruthy();
    expect(screen.getByRole('link', { name: en.health.landing.openConversations }).getAttribute('href')).toBe('/inbox');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('re-probes indeterminate when HealthLandingPage mounts after retryNotBefore passes and activates legacy', async () => {
    vi.useFakeTimers();
    installIosBridge();
    const landingReq: HealthRequest = { ...baseRequest, id: 'mreq_ffffffffffffffffffffffffffffffff' };
    let healthy = false;
    let versionCalls = 0;
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') {
        versionCalls += 1;
        return healthy
          ? Response.json({ current: '3.2.10' })
          : Response.json({ error: 'down' }, { status: 503 });
      }
      if (url === `/api/mobile/requests/${landingReq.id}`) return Response.json(landingReq);
      throw new Error(`unexpected ${url}`);
    });

    const first = mount(landing, `/mobile/health/${landingReq.id}`);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000 + 5_000 + 15_000); });
    expect(versionCalls).toBe(4);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    first.unmount();

    // After retryNotBefore elapses, opening the landing page again re-probes and loads the legacy card.
    healthy = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    mount(landing, `/mobile/health/${landingReq.id}`);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(versionCalls).toBe(5);
    expect(fetchMock.mock.calls.filter(([u]) => u === `/api/mobile/requests/${landingReq.id}`)).toHaveLength(1);
    expect(screen.getByRole('button', { name: en.health.authorize })).toBeTruthy();
  });

  it('runs the full legacy flow after a positive legacy /api/version response', async () => {
    vi.useFakeTimers();
    const call = installIosBridge();
    const legacyReq: HealthRequest = { ...baseRequest, id: 'mreq_cccccccccccccccccccccccccccccccc' };
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/version') return Response.json({ current: '3.2.10' });
      if (url === `/api/mobile/requests/${legacyReq.id}`) return Response.json(legacyReq);
      if (url === '/api/mobile/pairings') return Response.json({ pairing_code: 'legacy-code' });
      throw new Error(`unexpected ${url}`);
    });

    mount(<HealthRequestCard request={legacyReq} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => u === `/api/mobile/requests/${legacyReq.id}`)).toHaveLength(1);
    const button = screen.getByRole('button', { name: en.health.authorize }) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    fireEvent.click(button);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/mobile/pairings')).toHaveLength(1);
    expect(call).toHaveBeenCalledWith('health.connect', { requestId: legacyReq.id, pairingCode: 'legacy-code' });
  });
});
