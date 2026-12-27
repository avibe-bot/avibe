/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { HarnessPage } from './HarnessPage';

type FakeApi = {
  getWorkbenchPrefs: ReturnType<typeof vi.fn>;
  setBackgroundWorkBannerEnabled: ReturnType<typeof vi.fn>;
  getHarnessBootstrap: ReturnType<typeof vi.fn>;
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

afterEach(cleanup);

describe('HarnessPage load errors and refusal handling', () => {
  it('hides 0 counts and empty state on initial failure, keeps runs on 500 refresh, and drops them on 403 refusal', async () => {
    const api: FakeApi = {
      getWorkbenchPrefs: vi.fn().mockResolvedValue({ background_work_banner_enabled: true }),
      setBackgroundWorkBannerEnabled: vi.fn().mockResolvedValue({ background_work_banner_enabled: true }),
      getHarnessBootstrap: vi
        .fn()
        .mockRejectedValueOnce(Object.assign(new Error('raw database stack'), { status: 500 }))
        .mockResolvedValueOnce(populatedBootstrap)
        .mockRejectedValueOnce(Object.assign(new Error('transient timeout'), { status: 503 }))
        .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 })),
      listVibeAgents: vi.fn().mockResolvedValue({ ok: true, agents: [], default_agent_name: null }),
      connectWorkbenchEvents: vi.fn().mockReturnValue(() => {}),
    };
    apiRef.current = api;

    render(
      <I18nextProvider i18n={i18n}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: capabilitiesFor('owner'),
          }}
        >
          <MemoryRouter initialEntries={['/harness?tab=runs']}>
            <HarnessPage />
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      </I18nextProvider>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(en.waits.loadErrorInitial);
    expect(alert.textContent).not.toContain('raw database stack');
    expect(screen.queryByText(en.harness.emptyRuns)).toBeNull();
    // Tab button must not display a bogus 0 count before first success.
    expect(screen.getByRole('button', { name: en.harness.tabs.runs }).textContent).not.toContain('0');

    fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
    expect(await screen.findByText('Nightly report')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.common.refresh }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.loadError));
    expect(screen.getByText('Nightly report')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.common.refresh }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial));
    expect(screen.queryByText('Nightly report')).toBeNull();
    expect(screen.getByRole('button', { name: en.harness.tabs.runs }).textContent).not.toContain('0');
  });
});
