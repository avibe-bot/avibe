/* @vitest-environment jsdom */

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import { BotsContext, type BotsState } from '../../../context/BotsContext';
import type { VibeAgentBrief } from '../../../context/ApiContext';
import type { Bot } from '../../../lib/bots';
import { rememberModelLabels } from '../../../lib/modelLabelMemory';
import { BotProfileDialog } from './BotProfileDialog';

const mocks = vi.hoisted(() => ({
  api: {
    listVibeAgents: vi.fn(),
    createBot: vi.fn(),
    setBot: vi.fn(),
    updateBot: vi.fn(),
    uploadBotAvatar: vi.fn(),
    suggestBotHandle: vi.fn(),
  },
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
  display_name: '阿白',
  avatar: null,
  role: 'Main partner',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: false,
};

const makeBotsState = (bots: Bot[]): BotsState => ({
  enabled: true,
  canManage: true,
  bots,
  loaded: true,
  listed: true,
  limit: null,
  atLimit: false,
  mainBotUnavailable: null,
  mainBot: bots[0] ?? null,
  statusBySession: {},
  profileRequest: null,
  openProfile: vi.fn(),
  closeProfile: vi.fn(),
  refresh: vi.fn(),
  afterWrite: vi.fn(),
  botForHandle: (h) => bots.find((b) => b.handle === h),
  botForAgent: (name) => bots.find((b) => b.agent_name === name),
  botForSession: (sid) => bots.find((b) => b.session_id === sid),
  displayName: (b) => b.display_name || 'Vibey',
  holdOrder: () => () => {},
  setHideDetails: vi.fn().mockResolvedValue(true),
});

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
});

afterEach(() => cleanup());

describe('BotProfileDialog main partner model refresh', () => {
  it('updates the main partner model line when BotsProvider refreshes bots (on bots.changed / onConnected) while create new-partner tab is open', async () => {
    let current = makeMainAgent('claude-opus-5-5', 'medium');
    mocks.api.listVibeAgents.mockImplementation(async () => ({
      ok: true,
      agents: [current],
      default_agent_name: 'vibey',
    }));

    const { rerender } = render(
      <BotsContext.Provider value={makeBotsState([mainBot])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'new' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await waitFor(() =>
      expect(screen.getByText(/bots\.dialog\.advancedFollows.*"name":"阿白".*claude-opus-5-5 · chat\.picker\.effortOptions\.medium/)).toBeTruthy(),
    );
    expect(screen.getByText('bots.dialog.roleHint')).toBeTruthy();

    // BotsProvider publishes a fresh `bots` array after bots.changed / onConnected.
    current = makeMainAgent('gpt-6-astra', 'high');
    rerender(
      <BotsContext.Provider value={makeBotsState([{ ...mainBot }])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'new' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await waitFor(() =>
      expect(screen.getByText(/gpt-6-astra · chat\.picker\.effortOptions\.high/)).toBeTruthy(),
    );
  });

  it('names the friendly inherited model that create_bot will actually take (falling back to built-in vibey when main has no model yet)', async () => {
    rememberModelLabels('vibey', { 'claude-opus-5-6': 'Claude Opus 5.6' });
    const mainWithoutModel: VibeAgentBrief = {
      ...makeMainAgent('', ''),
      model: null,
      reasoning_effort: null,
    };
    const vibeyBuiltin: VibeAgentBrief = {
      id: 'agent-vibey',
      name: 'vibey',
      display_name: 'vibey',
      description: '',
      backend: 'vibey',
      model: 'claude-opus-5-6',
      reasoning_effort: 'high',
      enabled: true,
      archived: false,
      archived_at: null,
      source: 'builtin',
      updated_at: '2026-12-24T00:00:00Z',
    };
    mocks.api.listVibeAgents.mockResolvedValue({
      ok: true,
      agents: [mainWithoutModel, vibeyBuiltin],
      default_agent_name: 'vibey',
    });

    render(
      <BotsContext.Provider value={makeBotsState([mainBot])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'new' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await waitFor(() =>
      expect(screen.getByText(/bots\.dialog\.advancedFollows.*"name":"阿白".*Claude Opus 5\.6 · chat\.picker\.effortOptions\.high/)).toBeTruthy(),
    );
  });

  it('does not re-read agents on bots refresh in edit mode or on the existing-agent tab', async () => {
    mocks.api.listVibeAgents.mockResolvedValue({
      ok: true,
      agents: [makeMainAgent('claude-opus-5-5', 'medium')],
      default_agent_name: 'vibey',
    });

    const { rerender } = render(
      <BotsContext.Provider value={makeBotsState([mainBot])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'edit', handle: 'main' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(1));

    rerender(
      <BotsContext.Provider value={makeBotsState([{ ...mainBot }])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'edit', handle: 'main' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(1);

    rerender(
      <BotsContext.Provider value={makeBotsState([mainBot])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'agent' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );
    await waitFor(() => expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(2));

    rerender(
      <BotsContext.Provider value={makeBotsState([{ ...mainBot }])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'agent' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(2);
  });
});
