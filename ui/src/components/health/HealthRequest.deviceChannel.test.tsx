/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { forgetDeviceLinkAttempts } from '@/lib/deviceLink';
import type { HealthRequest } from '@/lib/healthRequests';
import HealthLandingPage, { HealthRequestCard } from './HealthRequest';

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

    // Coalesced single /api/version call; zero legacy Health requests, pairings, polls, or native calls.
    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    expect(call).not.toHaveBeenCalled();

    // Historical record stays visible with title, metrics, and neutral note; no authorize/retry button.
    expect(screen.getAllByText(en.health.title.connect)).toHaveLength(2);
    expect(screen.getAllByText('Steps, Activity, Workouts, Sleep')).toHaveLength(2);
    expect(screen.getAllByText(expectedNote)).toHaveLength(2);
    expect(screen.queryByRole('button')).toBeNull();
    view.unmount();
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

    expect(fetchMock.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/mobile/'))).toHaveLength(0);
    expect(screen.getByText(en.health.loadError)).toBeTruthy();
    expect(screen.getByRole('link', { name: en.health.landing.openConversations }).getAttribute('href')).toBe('/inbox');
    expect(screen.queryByRole('button')).toBeNull();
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
