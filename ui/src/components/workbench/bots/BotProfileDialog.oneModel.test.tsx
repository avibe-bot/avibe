/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
vi.mock('../AgentRoutePicker', () => ({
  AgentRoutePicker: ({ onChange }: { onChange?: (patch: { reasoning_effort?: string }) => void }) => (
    <div data-testid="dialog-picker">
      <button type="button" onClick={() => onChange?.({ reasoning_effort: 'high' })}>
        set-effort-high
      </button>
    </div>
  ),
}));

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

describe('BotProfileDialog main partner model refresh & Decision 10', () => {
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

  it('Decision 10a + 10b: when main has no model yet, shows advancedInherited (without main name) and keeps inherited model when only effort changes', async () => {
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
      reasoning_effort: 'medium',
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

    // 10b: uses advancedInherited without naming the main partner
    const toggleBtn = await waitFor(() =>
      screen.getByRole('button', { name: /bots\.dialog\.advancedInherited.*Claude Opus 5\.6/ }),
    );
    expect(toggleBtn.textContent).not.toContain('阿白');

    // 10a: open Advanced and change ONLY effort -> still names Claude Opus 5.6 alongside high effort
    fireEvent.click(toggleBtn);
    fireEvent.click(screen.getByRole('button', { name: 'set-effort-high' }));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /bots\.dialog\.advancedModel.*Claude Opus 5\.6 · chat\.picker\.effortOptions\.high/ })).toBeTruthy(),
    );
  });

  it('Decision 10c: when neither main nor built-in vibey has a model, shows plain advancedPlain without defaultAgent fallback', async () => {
    const mainWithoutModel: VibeAgentBrief = {
      ...makeMainAgent('', ''),
      model: null,
      reasoning_effort: null,
    };
    const vibeyWithoutModel: VibeAgentBrief = {
      id: 'agent-vibey',
      name: 'vibey',
      display_name: 'vibey',
      description: '',
      backend: 'vibey',
      model: null,
      reasoning_effort: null,
      enabled: true,
      archived: false,
      archived_at: null,
      source: 'builtin',
      updated_at: '2026-12-24T00:00:00Z',
    };
    mocks.api.listVibeAgents.mockResolvedValue({
      ok: true,
      agents: [mainWithoutModel, vibeyWithoutModel],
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
      expect(screen.getByRole('button', { name: 'bots.dialog.advancedPlain' })).toBeTruthy(),
    );
    expect(screen.queryByText(/newSession\.defaultAgent/)).toBeNull();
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

  it('offers an Agent that was a partner before under the name and face it had, and keeps what the user types', async () => {
    const helper: VibeAgentBrief = { ...makeMainAgent('m', ''), id: 'agent-h', name: 'helper2', display_name: 'helper2', source: 'user', bot: null, former_bot: { handle: 'helper', display_name: '小助手', avatar: { kind: 'emoji', emoji: '🦊', hue: 40 } } };
    mocks.api.listVibeAgents.mockResolvedValue({ ok: true, agents: [helper, { ...helper, id: 'agent-n', name: 'novice', display_name: 'novice', former_bot: null }], default_agent_name: 'vibey' });
    mocks.api.setBot.mockResolvedValue({ ...mainBot, handle: 'helper', builtin: false, session_id: 'ses_helper' });
    render(
      <BotsContext.Provider value={makeBotsState([mainBot])}>
        <MemoryRouter>
          <BotProfileDialog request={{ kind: 'create', tab: 'agent', agentName: 'helper2' }} onClose={vi.fn()} />
        </MemoryRouter>
      </BotsContext.Provider>,
    );
    const name = await screen.findByLabelText<HTMLInputElement>('bots.dialog.displayName');
    await waitFor(() => expect(name.value).toBe('小助手'));
    expect(screen.getByText('🦊')).toBeTruthy();
    expect(screen.getByText('bots.handle:{"handle":"helper"}')).toBeTruthy();

    // What he typed for one does not go onto the next.
    fireEvent.change(name, { target: { value: '小助手二号' } });
    fireEvent.click(screen.getByRole('radio', { name: /novice/ }));
    await waitFor(() => expect(name.value).toBe('novice'));
    fireEvent.click(screen.getByRole('radio', { name: /helper2/ }));
    await waitFor(() => expect(name.value).toBe('小助手'));
    fireEvent.click(screen.getByRole('button', { name: 'bots.dialog.set' }));
    await waitFor(() => expect(mocks.api.setBot).toHaveBeenCalledWith({ agent_name: 'helper2', display_name: '小助手' }));

    // The default is the letter, not the face it had.
    fireEvent.click(screen.getByRole('button', { name: 'bots.dialog.avatar' }));
    fireEvent.click(await screen.findByRole('button', { name: 'bots.avatarPicker.useDefault' }));
    expect(screen.queryByText('🦊')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'bots.dialog.set' }));
    await waitFor(() => expect(mocks.api.setBot).toHaveBeenLastCalledWith({ agent_name: 'helper2', display_name: '小助手', avatar: null }));
  });
});
