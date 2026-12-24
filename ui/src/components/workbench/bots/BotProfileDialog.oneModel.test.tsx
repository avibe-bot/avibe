/* @vitest-environment jsdom */

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import { BotsContext, type BotsState } from '../../../context/BotsContext';
import type { VibeAgentBrief, WorkbenchEventHandlers } from '../../../context/ApiContext';
import type { Bot } from '../../../lib/bots';
import { BotProfileDialog } from './BotProfileDialog';

const mocks = vi.hoisted(() => ({
  api: {
    listVibeAgents: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    createBot: vi.fn(),
    setBot: vi.fn(),
    updateBot: vi.fn(),
    uploadBotAvatar: vi.fn(),
    suggestBotHandle: vi.fn(),
  },
  handlers: null as WorkbenchEventHandlers | null,
}));

vi.mock('../../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../../context/ApiContext')>('../../../context/ApiContext');
  return { ...actual, useApi: () => mocks.api };
});
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key}:${JSON.stringify(values)}` : key,
  }),
}));
vi.mock('../AgentRoutePicker', () => ({ AgentRoutePicker: () => <div data-testid="dialog-picker" /> }));

const mainBot: Bot = {
  handle: 'main',
  display_name: 'Vibey',
  avatar: null,
  role: 'Main partner',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: false,
};

const botsState: BotsState = {
  enabled: true,
  canManage: true,
  bots: [mainBot],
  loaded: true,
  listed: true,
  limit: null,
  atLimit: false,
  mainBotUnavailable: null,
  mainBot,
  statusBySession: {},
  profileRequest: null,
  openProfile: vi.fn(),
  closeProfile: vi.fn(),
  refresh: vi.fn(),
  afterWrite: vi.fn(),
  botForHandle: (h) => (h === 'main' ? mainBot : undefined),
  botForAgent: (name) => (name === 'main' ? mainBot : undefined),
  botForSession: (sid) => (sid === 'ses_main' ? mainBot : undefined),
  displayName: (b) => b.display_name || 'Vibey',
  holdOrder: () => () => {},
};

const makeMainAgent = (model: string, reasoning_effort: string): VibeAgentBrief => ({
  id: 'agent-main',
  name: 'main',
  display_name: 'main',
  description: '',
  backend: 'vibey',
  model,
  reasoning_effort,
  enabled: true,
  archived: false,
  archived_at: null,
  source: 'builtin',
  updated_at: '2026-12-24T00:00:00Z',
  bot: { handle: 'main', display_name: 'Vibey', builtin: true },
});

beforeEach(() => {
  vi.clearAllMocks();
  mocks.handlers = null;
  mocks.api.connectWorkbenchEvents.mockImplementation((h: WorkbenchEventHandlers) => {
    mocks.handlers = h;
    return () => {
      if (mocks.handlers === h) mocks.handlers = null;
    };
  });
});

afterEach(() => cleanup());

describe('BotProfileDialog main partner model refresh', () => {
  it('updates the main partner model line on bots.changed while the create new-partner tab is open', async () => {
    let current = makeMainAgent('claude-opus-5-5', 'medium');
    mocks.api.listVibeAgents.mockImplementation(async () => ({
      ok: true,
      agents: [current],
      default_agent_name: 'vibey',
    }));

    render(
      <BotsContext.Provider value={botsState}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'new' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await waitFor(() =>
      expect(screen.getByText(/claude-opus-5-5 · medium/)).toBeTruthy(),
    );

    current = makeMainAgent('gpt-6-astra', 'high');
    act(() => mocks.handlers?.onBotsChanged?.({ handle: 'main' }));

    await waitFor(() =>
      expect(screen.getByText(/gpt-6-astra · high/)).toBeTruthy(),
    );

    // Reconnect gap -> onConnected refreshes the main partner model line too.
    current = makeMainAgent('claude-sonnet-5-6', 'low');
    act(() => mocks.handlers?.onConnected?.());

    await waitFor(() =>
      expect(screen.getByText(/claude-sonnet-5-6 · low/)).toBeTruthy(),
    );
  });

  it('does not subscribe to workbench events in edit mode or on the existing-agent tab', async () => {
    mocks.api.listVibeAgents.mockResolvedValue({
      ok: true,
      agents: [makeMainAgent('claude-opus-5-5', 'medium')],
      default_agent_name: 'vibey',
    });

    const { rerender } = render(
      <BotsContext.Provider value={botsState}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'edit', handle: 'main' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(1));
    expect(mocks.api.connectWorkbenchEvents).not.toHaveBeenCalled();

    rerender(
      <BotsContext.Provider value={botsState}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'agent' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );
    await waitFor(() => expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(2));
    expect(mocks.api.connectWorkbenchEvents).not.toHaveBeenCalled();
  });
});
