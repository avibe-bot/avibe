/* @vitest-environment jsdom */

import type { TFunction } from 'i18next';
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { createHarnessApi } from '../../lib/apiClient/domains/harnessApi';
import { createApiTransport } from '../../lib/apiClient/transport';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { HarnessPage } from './HarnessPage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

type FakeApi = {
  getWorkbenchPrefs: ReturnType<typeof vi.fn>;
  setBackgroundWorkBannerEnabled: ReturnType<typeof vi.fn>;
  getHarnessBootstrap: (...args: unknown[]) => Promise<unknown>;
  getHarnessRun: (...args: unknown[]) => Promise<unknown>;
  listVibeAgents: ReturnType<typeof vi.fn>;
  connectWorkbenchEvents: ReturnType<typeof vi.fn>;
};

const apiRef = vi.hoisted(() => ({ current: null as FakeApi | null }));

vi.mock('../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../context/ApiContext')>('../../context/ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});
vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const sampleRun = {
  id: 'run_1',
  run_type: 'task',
  definition_id: 'task_1',
  definition_kind: 'task',
  definition_name: 'Nightly report',
  status: 'succeeded',
  agent_name: 'vibey',
  created_at: '2026-12-27T08:00:00Z',
  started_at: '2026-12-27T08:00:01Z',
  finished_at: '2026-12-27T08:00:05Z',
  output_excerpt: 'All good',
  last_error: null,
};

const populatedBootstrap = {
  counts: {
    tasks: { total: 1, running: 0, waiting: 1, paused: 0, finished: 0 },
    watches: { total: 2, running: 1, waiting: 1, paused: 0, finished: 0 },
    runs: { all: 4, queued: 0, running: 0, succeeded: 4, failed: 0, canceled: 0 },
  },
  page: {
    runs: [sampleRun],
    counts: { all: 4, queued: 0, running: 0, succeeded: 4, failed: 0, canceled: 0 },
    has_more: false,
  },
};

const renderPage = (api: FakeApi, entry = '/harness?tab=runs') => {
  apiRef.current = api;
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: capabilitiesFor('owner'),
        }}
      >
        <MemoryRouter initialEntries={[entry]}>
          <HarnessPage />
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  apiFetch.mockReset();
});

describe('HarnessPage load errors and refusal handling', () => {
  it('shows the page sentence on a real-transport 400 with no toast, and uses waits.open.loadError when a single run fails to open', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const showToast = vi.fn();
    const realHarness = createHarnessApi(
      createApiTransport({ showToast, tRef: { current: ((k: string) => k) as TFunction } }),
    );
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

    apiFetch
      .mockResolvedValueOnce(json({ ok: false, error: "'utf-8' codec can't encode characters" }, 400))
      .mockResolvedValueOnce(json(populatedBootstrap, 200))
      .mockResolvedValueOnce(json({ ok: false, error: 'run detail unreadable' }, 400));

    renderPage({
      getWorkbenchPrefs: vi.fn().mockResolvedValue({ background_work_banner_enabled: true }),
      setBackgroundWorkBannerEnabled: vi.fn().mockResolvedValue({ background_work_banner_enabled: true }),
      getHarnessBootstrap: (params) => realHarness.getHarnessBootstrap(params as never),
      getHarnessRun: (runId, opts) => realHarness.getHarnessRun(runId as string, opts as never),
      listVibeAgents: vi.fn().mockResolvedValue({ ok: true, agents: [], default_agent_name: null }),
      connectWorkbenchEvents: vi.fn().mockReturnValue(() => {}),
    });

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(en.waits.loadErrorInitial);
    expect(alert.textContent).not.toContain('codec');
    expect(screen.queryByText(en.harness.emptyRuns)).toBeNull();
    expect(screen.getByRole('button', { name: en.harness.tabs.runs }).textContent).not.toContain('0');
    expect(showToast).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
    expect((await screen.findAllByText('Nightly report')).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: 'Nightly report' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.open.loadError));
    expect(showToast).not.toHaveBeenCalled();
  });

  it('keeps runs on 500 refresh and drops them on 403 refusal', async () => {
    renderPage({
      getWorkbenchPrefs: vi.fn().mockResolvedValue({ background_work_banner_enabled: true }),
      setBackgroundWorkBannerEnabled: vi.fn().mockResolvedValue({ background_work_banner_enabled: true }),
      getHarnessBootstrap: vi
        .fn()
        .mockResolvedValueOnce(populatedBootstrap)
        .mockRejectedValueOnce(Object.assign(new Error('transient timeout'), { status: 503 }))
        .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 })),
      getHarnessRun: vi.fn().mockResolvedValue({ ok: true, run: sampleRun }),
      listVibeAgents: vi.fn().mockResolvedValue({ ok: true, agents: [], default_agent_name: null }),
      connectWorkbenchEvents: vi.fn().mockReturnValue(() => {}),
    });

    expect((await screen.findAllByText('Nightly report')).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: en.common.refresh }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.loadError));
    expect(screen.getAllByText('Nightly report').length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: en.common.refresh }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial));
    expect(screen.queryByText('Nightly report')).toBeNull();
    expect(screen.getByRole('button', { name: en.harness.tabs.runs }).textContent).not.toContain('0');
  });
});
