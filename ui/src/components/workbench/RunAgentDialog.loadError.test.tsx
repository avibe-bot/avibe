/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { TFunction } from 'i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VibeAgentFull } from '../../context/ApiContext';
import { createProjectsApi } from '../../lib/apiClient/domains/projectsApi';
import { createApiTransport } from '../../lib/apiClient/transport';
import { CreateViaChatDialog } from './CreateViaChatDialog';
import { RunAgentDialog } from './RunAgentDialog';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

const showToast = vi.hoisted(() => vi.fn());
const api = vi.hoisted(() => ({
  listProjects: vi.fn(),
  createSession: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const PROJECT = {
  id: 'proj-1',
  display_name: 'Alpha Project',
  folder_path: '/tmp/alpha',
  created_at: '2026-10-01T00:00:00Z',
  last_active_at: '2026-10-02T00:00:00Z',
  capabilities: { can_chat: true },
};

const AGENT: VibeAgentFull = {
  id: 'agt-1',
  name: 'vibey',
  display_name: 'Vibey',
  description: null,
  backend: 'vibey',
  model: null,
  reasoning_effort: null,
  enabled: true,
  archived: false,
  archived_at: null,
  source: 'user',
  updated_at: '2026-10-01T00:00:00Z',
} as VibeAgentFull;

const wireRealProjectsApi = () => {
  const transport = createApiTransport({
    showToast,
    t: ((key: string) => key) as unknown as TFunction,
  });
  const realApi = createProjectsApi(transport);
  api.listProjects.mockImplementation((...args: Parameters<typeof realApi.listProjects>) =>
    realApi.listProjects(...args),
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  wireRealProjectsApi();
});

afterEach(() => {
  cleanup();
});

describe('RunAgentDialog and CreateViaChatDialog load-error states', () => {
  it('RunAgentDialog stops spinning on HTTP 400 without toast or raw exception, then recovers on Retry', async () => {
    apiFetch
      .mockImplementationOnce(async () => jsonResponse({ detail: 'raw-400-projects-boom' }, 400))
      .mockImplementationOnce(async () => jsonResponse({ projects: [PROJECT] }));

    render(
      <MemoryRouter>
        <RunAgentDialog agent={AGENT} onClose={vi.fn()} />
      </MemoryRouter>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('waits.loadErrorInitial');
    expect(screen.queryByText(/raw-400-projects-boom/)).toBeNull();
    expect(screen.queryByText('common.loading')).toBeNull();
    expect(screen.queryByText('agents.runDialog.noProject')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));

    expect(await screen.findByRole('option', { name: 'Alpha Project' })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('CreateViaChatDialog keeps chosen kind across Retry on HTTP 400 with quiet transport, and clears on 403 refusal', async () => {
    apiFetch
      .mockImplementationOnce(async () => jsonResponse({ detail: 'raw-400-harness-boom' }, 400))
      .mockImplementationOnce(async () => jsonResponse({ detail: 'forbidden' }, 403))
      .mockImplementationOnce(async () => jsonResponse({ projects: [PROJECT] }));

    render(
      <MemoryRouter>
        <CreateViaChatDialog kind="task" chooseKind onClose={vi.fn()} />
      </MemoryRouter>,
    );

    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.getByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText(/raw-400-harness-boom/)).toBeNull();
    expect(screen.queryByText('common.loading')).toBeNull();
    expect(screen.queryByText('harness.createDialog.noProject')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    // Switch kind to watch before retrying — Retry must preserve the user's choice.
    const watchRadio = screen.getByRole('radio', { name: 'waits.kind.watch' });
    fireEvent.click(watchRadio);
    expect(watchRadio.getAttribute('aria-checked')).toBe('true');

    // First retry hits 403 refusal: still shows calm error + Retry without toast or empty state.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(watchRadio.getAttribute('aria-checked')).toBe('true');
    expect(showToast).not.toHaveBeenCalled();

    // Second retry succeeds and keeps watch selected.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByRole('option', { name: 'Alpha Project' })).toBeTruthy();
    expect(watchRadio.getAttribute('aria-checked')).toBe('true');
  });
});
