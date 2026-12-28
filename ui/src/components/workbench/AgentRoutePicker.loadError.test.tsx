/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { TFunction } from 'i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VibeAgentBrief } from '../../context/ApiContext';
import { createModelsApi } from '../../lib/apiClient/domains/modelsApi';
import { createApiTransport } from '../../lib/apiClient/transport';
import { AgentRoutePickerMenu } from './AgentRoutePickerMenu';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

const showToast = vi.hoisted(() => vi.fn());
const api = vi.hoisted(() => ({
  readModelHubAgentCatalogForModelPicker: vi.fn(),
  claudeModels: vi.fn(),
  codexModels: vi.fn(),
  antigravityModels: vi.fn(),
  readOpencodeOptionsForModelPicker: vi.fn(),
  getHomePreferences: vi.fn(async () => ({ vibey_hint_viewed: [] })),
  updateHomePreferences: vi.fn(async () => ({ ok: true })),
  getModelHubAgents: vi.fn(async () => ({ ok: true, agents: [] })),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_manage_instance: false },
  }),
}));
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({ bots: [], listed: true, canManage: false }),
}));
vi.mock('../../lib/useSourceNames', () => ({ useSourceNames: () => ({}) }));
vi.mock('../../lib/useAddModelDialog', () => ({
  useAddModelDialog: () => ({ open: vi.fn(), dialog: null }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const CLAUDE_AGENT: VibeAgentBrief = {
  id: 'agt-claude',
  name: 'claude',
  display_name: 'Claude',
  backend: 'claude',
  model: null,
  reasoning_effort: null,
  enabled: true,
} as VibeAgentBrief;

const VIBEY_AGENT: VibeAgentBrief = {
  id: 'agt-vibey',
  name: 'vibey',
  display_name: 'Vibey',
  backend: 'vibey',
  model: null,
  reasoning_effort: null,
  enabled: true,
} as VibeAgentBrief;

const ANTIGRAVITY_AGENT: VibeAgentBrief = {
  id: 'agt-ag',
  name: 'antigravity',
  display_name: 'Antigravity',
  backend: 'antigravity',
  model: null,
  reasoning_effort: null,
  enabled: true,
} as VibeAgentBrief;

const wireRealModelsApi = () => {
  const transport = createApiTransport({
    showToast,
    t: ((key: string) => key) as unknown as TFunction,
  });
  const realApi = createModelsApi(transport);
  api.readModelHubAgentCatalogForModelPicker.mockImplementation(
    (backend: string) => realApi.readModelHubAgentCatalogForModelPicker(backend),
  );
  api.claudeModels.mockImplementation(
    (options?: { quiet?: boolean }) => realApi.claudeModels(options),
  );
  api.codexModels.mockImplementation(
    (options?: { quiet?: boolean }) => realApi.codexModels(options),
  );
  api.antigravityModels.mockImplementation(
    (options?: { quiet?: boolean }) => realApi.antigravityModels(options),
  );
  api.readOpencodeOptionsForModelPicker.mockImplementation(
    (options?: { quiet?: boolean }) => realApi.readOpencodeOptionsForModelPicker(options),
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  wireRealModelsApi();
});

afterEach(() => {
  cleanup();
});

describe('AgentRoutePickerMenu model catalog load-error states', () => {
  it('Claude: keeps active model row and effort ladder on HTTP 400 (quiet, no toast), then recovers on Retry', async () => {
    const onChange = vi.fn();
    let claudeAttempt = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path.includes('/api/models/agents/claude/models')) {
        // 403 on Hub is normal for chat-only users; must fall back silently to native list.
        return jsonResponse({ ok: false, detail: 'forbidden' }, 403);
      }
      if (path === '/api/claude/models') {
        claudeAttempt += 1;
        if (claudeAttempt === 1) {
          return jsonResponse({ detail: 'raw-400-claude-models' }, 400);
        }
        return jsonResponse({ ok: true, models: ['claude-opus-5'] });
      }
      return jsonResponse({ ok: true });
    });

    render(
      <MemoryRouter>
        <AgentRoutePickerMenu
          initialOpen
          value={{ agent_name: 'claude', agent_backend: 'claude', model: 'claude-sonnet-4' }}
          agents={[CLAUDE_AGENT]}
          onChange={onChange}
        />
      </MemoryRouter>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('waits.loadErrorInitial');
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(screen.queryByText(/raw-400-claude-models/)).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    // Current model stands as the active row and the backend's effort ladder stays usable.
    const modelColumn = within(screen.getByText('chat.picker.model').parentElement as HTMLElement);
    const activeModelRow = modelColumn.getByRole('button', { name: /claude-sonnet-4/i });
    expect(activeModelRow.className).toContain('text-cyan-ink');
    const highEffort = screen.getByRole('button', { name: 'chat.picker.effortOptions.high' });
    fireEvent.click(highEffort);
    expect(onChange).toHaveBeenCalledWith({ reasoning_effort: 'high' });

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));

    expect(await screen.findByRole('button', { name: /claude-opus-5/i })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('Vibey: keeps active model row and effort ladder when Hub is unread, and retains models on transient refresh failure', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    let hubOutcome: 'fail' | 'ok' = 'fail';
    apiFetch.mockImplementation(async (path: string) => {
      if (path.includes('/api/models/agents/vibey/models')) {
        if (hubOutcome === 'ok') {
          return jsonResponse({
            ok: true,
            agent: {
              backend: 'vibey',
              mode: 'hub',
              cli_present: false,
              catalog_models: [
                {
                  id: 'vibey-alpha',
                  display_name: 'Vibey Alpha',
                  locked: false,
                  routeable: true,
                  supports_reasoning: true,
                  reasoning_efforts: ['low', 'high'],
                },
              ],
            },
          });
        }
        return jsonResponse({ detail: 'hub-down' }, 500);
      }
      return jsonResponse({ ok: true });
    });

    render(
      <MemoryRouter>
        <AgentRoutePickerMenu
          initialOpen
          value={{ agent_name: 'vibey', agent_backend: 'vibey', model: 'vibey-current' }}
          agents={[VIBEY_AGENT]}
          onChange={onChange}
        />
      </MemoryRouter>,
    );

    // 1. Initial unread Hub shows waits.loadErrorInitial + Retry, never noModels,
    //    while keeping the current model row active and the effort ladder selectable.
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    const modelColumn = within(screen.getByText('chat.picker.model').parentElement as HTMLElement);
    const activeRow = modelColumn.getByRole('button', { name: /vibey-current/i });
    expect(activeRow.className).toContain('text-cyan-ink');
    fireEvent.click(screen.getByRole('button', { name: 'chat.picker.effortOptions.high' }));
    expect(onChange).toHaveBeenCalledWith({ reasoning_effort: 'high' });

    // 2. Retry succeeds and shows Vibey Alpha.
    hubOutcome = 'ok';
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByRole('button', { name: /Vibey Alpha/i })).toBeTruthy();

    // 3. Close and reopen: Hub hits transient 500 -> keeps Vibey Alpha + shows waits.loadError + Retry.
    hubOutcome = 'fail';
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('button', { name: /Vibey Alpha/i })).toBeNull());

    await user.click(screen.getByRole('button', { name: /Vibey/i }));
    expect(await screen.findByText('waits.loadError')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Vibey Alpha/i })).toBeTruthy();
  });

  it('drops previously loaded native models on HTTP 403 refusal through real transport', async () => {
    const user = userEvent.setup();
    let agCall = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path.includes('/api/models/agents/antigravity/models')) {
        return jsonResponse({ ok: false }, 404);
      }
      if (path === '/api/antigravity/models') {
        agCall += 1;
        if (agCall === 1) {
          return jsonResponse({ ok: true, models: ['ag-model-1'] });
        }
        return jsonResponse({ detail: 'forbidden' }, 403);
      }
      return jsonResponse({ ok: true });
    });

    render(
      <MemoryRouter>
        <AgentRoutePickerMenu
          initialOpen
          value={{ agent_name: 'antigravity', agent_backend: 'antigravity' }}
          agents={[ANTIGRAVITY_AGENT]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );

    expect(await screen.findByRole('button', { name: /ag-model-1/i })).toBeTruthy();

    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('button', { name: /ag-model-1/i })).toBeNull());

    await user.click(screen.getByRole('button', { name: /Antigravity/i }));
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /ag-model-1/i })).toBeNull();
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
  });

  it('shows Retry alert instead of noModels when a refresh fails after a previously empty catalog', async () => {
    const user = userEvent.setup();
    let hubCall = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path.includes('/api/models/agents/vibey/models')) {
        hubCall += 1;
        if (hubCall === 1) {
          return jsonResponse({
            ok: true,
            agent: {
              backend: 'vibey',
              mode: 'hub',
              cli_present: false,
              catalog_models: [],
            },
          });
        }
        return jsonResponse({ detail: 'refresh-failed' }, 500);
      }
      return jsonResponse({ ok: true });
    });

    render(
      <MemoryRouter>
        <AgentRoutePickerMenu
          initialOpen
          value={{ agent_name: 'vibey', agent_backend: 'vibey' }}
          agents={[VIBEY_AGENT]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );

    expect(await screen.findByText('chat.picker.noModels')).toBeTruthy();

    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByText('chat.picker.noModels')).toBeNull());

    await user.click(screen.getByRole('button', { name: /Vibey/i }));
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'common.retry' })).toBeTruthy();
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
  });
});
