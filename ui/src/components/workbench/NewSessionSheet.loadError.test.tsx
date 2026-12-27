/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { TFunction } from 'i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createBotsAgentsApi } from '../../lib/apiClient/domains/botsAgentsApi';
import { createApiTransport } from '../../lib/apiClient/transport';
import { NewSessionSheet } from './NewSessionSheet';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

const showToast = vi.hoisted(() => vi.fn());
const state = vi.hoisted(() => ({
  onAuthChanged: null as (() => void) | null,
  lastAgentsCount: -1,
}));

const api = vi.hoisted(() => ({
  listVibeAgents: vi.fn(),
  connectWorkbenchEvents: vi.fn(({ onAuthorizationChanged }: { onAuthorizationChanged?: () => void }) => {
    state.onAuthChanged = onAuthorizationChanged ?? null;
    return () => {
      state.onAuthChanged = null;
    };
  }),
  getWorkbenchPrefs: vi.fn(async () => ({ fast_mode_default: false })),
  setFastModeDefault: vi.fn(async () => ({ ok: true })),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({
    projects: [
      {
        id: 'proj-1',
        display_name: 'Alpha Project',
        folder_path: '/tmp/alpha',
        created_at: '2026-10-01T00:00:00Z',
        last_active_at: '2026-10-02T00:00:00Z',
        capabilities: { can_chat: true },
      },
    ],
    projectsLoaded: true,
    projectsError: null,
    createSessionForProject: vi.fn(),
  }),
}));
vi.mock('../../context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => ({ run: (fn: () => void) => fn() }),
}));
vi.mock('./ProjectPicker', () => ({
  ProjectPicker: () => <div data-testid="project-picker" />,
}));
vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: ({ agents }: { agents: unknown[] }) => {
    state.lastAgentsCount = agents.length;
    return <div data-testid="agent-route-picker" data-count={String(agents.length)} />;
  },
}));
vi.mock('./Composer', () => ({
  Composer: ({ actions, disabled }: { actions?: React.ReactNode; disabled?: boolean }) => (
    <div data-testid="composer" data-disabled={String(Boolean(disabled))}>
      {actions}
    </div>
  ),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const wireRealAgentsApi = () => {
  const transport = createApiTransport({
    showToast,
    t: ((key: string) => key) as unknown as TFunction,
  });
  const realApi = createBotsAgentsApi(transport);
  api.listVibeAgents.mockImplementation(
    (opts?: Parameters<typeof realApi.listVibeAgents>[0]) => realApi.listVibeAgents(opts),
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  state.onAuthChanged = null;
  state.lastAgentsCount = -1;
  wireRealAgentsApi();
});

afterEach(() => {
  cleanup();
});

describe('NewSessionSheet Agents read load-error states', () => {
  it('shows quiet waits.loadErrorInitial + Retry on HTTP 400, keeps prior agents on transient 500, and drops agents on 403 refusal', async () => {
    apiFetch
      .mockImplementationOnce(async () => jsonResponse({ detail: 'raw-400-agents-boom' }, 400))
      .mockImplementationOnce(async () =>
        jsonResponse({
          ok: true,
          agents: [
            {
              id: 'agt-1',
              name: 'vibey',
              display_name: 'Vibey',
              backend: 'vibey',
              enabled: true,
              archived: false,
            },
          ],
          default_agent_name: 'vibey',
        }),
      )
      .mockImplementationOnce(async () => jsonResponse({ detail: 'transient-500' }, 500))
      .mockImplementationOnce(async () => jsonResponse({ detail: 'forbidden' }, 403));

    render(
      <MemoryRouter>
        <NewSessionSheet open onClose={vi.fn()} onOpen={vi.fn()} />
      </MemoryRouter>,
    );

    // 1. Initial HTTP 400: calm waits.loadErrorInitial + Retry, zero raw toast, Composer disabled.
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText(/raw-400-agents-boom/)).toBeNull();
    expect(screen.getByTestId('composer').getAttribute('data-disabled')).toBe('true');
    expect(showToast).not.toHaveBeenCalled();

    // 2. Retry disables while in flight, then succeeds -> agents loaded and Composer enabled.
    let resolveRetry!: (res: Response) => void;
    apiFetch
      .mockReset()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveRetry = resolve;
          }),
      )
      .mockImplementationOnce(async () => jsonResponse({ detail: 'transient-500' }, 500))
      .mockImplementationOnce(async () => jsonResponse({ detail: 'forbidden' }, 403));

    const retryButton = screen.getByRole('button', { name: 'common.retry' }) as HTMLButtonElement;
    fireEvent.click(retryButton);
    await waitFor(() => expect(retryButton.disabled).toBe(true));

    await act(async () => {
      resolveRetry(
        jsonResponse({
          ok: true,
          agents: [
            {
              id: 'agt-1',
              name: 'vibey',
              display_name: 'Vibey',
              backend: 'vibey',
              enabled: true,
              archived: false,
            },
          ],
          default_agent_name: 'vibey',
        }),
      );
    });
    await waitFor(() => {
      expect(screen.getByTestId('agent-route-picker').getAttribute('data-count')).toBe('1');
      expect(screen.getByTestId('composer').getAttribute('data-disabled')).toBe('false');
    });
    expect(screen.queryByText('waits.loadErrorInitial')).toBeNull();

    // 3. Transient 500 on authorization refresh keeps prior agents and shows waits.loadError + Retry.
    await act(async () => {
      state.onAuthChanged?.();
    });
    expect(await screen.findByText('waits.loadError')).toBeTruthy();
    expect(screen.getByTestId('agent-route-picker').getAttribute('data-count')).toBe('1');
    expect(showToast).not.toHaveBeenCalled();

    // 4. Retry hits 403 refusal -> drops prior agents immediately and shows waits.loadErrorInitial.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() => {
      expect(screen.getByTestId('agent-route-picker').getAttribute('data-count')).toBe('0');
      expect(screen.getByTestId('composer').getAttribute('data-disabled')).toBe('true');
    });
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(showToast).not.toHaveBeenCalled();
  });
});
