/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
  it('shows quiet inline error + Retry on HTTP 400 (never chat.picker.noModels or raw toast), then recovers', async () => {
    let claudeAttempt = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path.includes('/api/models/agents/claude/models')) {
        return jsonResponse({ ok: false }, 404);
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
          value={{ agent_name: 'claude', agent_backend: 'claude' }}
          agents={[CLAUDE_AGENT]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('waits.loadErrorInitial');
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(screen.queryByText(/raw-400-claude-models/)).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));

    expect(await screen.findByRole('button', { name: /claude-opus-5/i })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows error + Retry on unreadable Hub for non-CLI vibey backend, keeps rows on transient refresh failure, and drops rows on 403 refusal', async () => {
    const user = userEvent.setup();
    let hubCall = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path.includes('/api/models/agents/vibey/models')) {
        hubCall += 1;
        if (hubCall === 1) {
          // Initial Hub failure: must NOT show chat.picker.noModels.
          return jsonResponse({ detail: 'hub-down' }, 500);
        }
        if (hubCall === 2) {
          // Retry succeeds with a Hub catalog.
          return jsonResponse({
            ok: true,
            agent: {
              agent: 'vibey',
              mode: 'gateway',
              cli_present: false,
              catalog_models: [
                {
                  id: 'vibey-alpha',
                  display_name: 'Vibey Alpha',
                  locked: false,
                  routeable: true,
                  supports_reasoning: false,
                },
              ],
            },
          });
        }
        if (hubCall === 3) {
          // Transient later-read failure: prior model stays with inline waits.loadError + Retry.
          return jsonResponse({ detail: 'transient-500' }, 500);
        }
        // Authorization refusal (403): must drop previously loaded models immediately.
        return jsonResponse({ detail: 'forbidden' }, 403);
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

    // 1. Initial failure for non-CLI vibey backend shows waits.loadErrorInitial + Retry, not noModels.
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();

    // 2. Retry succeeds and shows Vibey Alpha.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByRole('button', { name: /Vibey Alpha/i })).toBeTruthy();

    // 3. Close and reopen: Hub re-reads and hits transient 500 -> keeps Vibey Alpha + shows waits.loadError + Retry.
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('button', { name: /Vibey Alpha/i })).toBeNull());

    await user.click(screen.getByRole('button', { name: /Vibey/i }));
    expect(await screen.findByText('waits.loadError')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Vibey Alpha/i })).toBeTruthy();

    // 4. Retry hits 403 refusal -> drops Vibey Alpha immediately and shows waits.loadErrorInitial.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Vibey Alpha/i })).toBeNull();
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
  });
});
