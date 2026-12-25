/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type { SessionRuntimeState, SessionSpeed, VibeAgentBrief, WorkbenchEventHandlers, WorkbenchSession } from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import type { Bot } from '../../lib/bots';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';

const mocks = vi.hoisted(() => ({
  api: {
    cancelSession: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    getCachedSessionDraft: vi.fn(),
    getSession: vi.fn(),
    getSessionActivity: vi.fn(),
    getSessionActivityGroup: vi.fn(),
    getSessionBootstrap: vi.fn(),
    getTurnState: vi.fn(),
    getWorkbenchPrefs: vi.fn(),
    listSessionMessages: vi.fn(),
    listSessionQueue: vi.fn(),
    waitForAgentActivityConfigMutations: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    recoverSessionDraftAfterRejectedSend: vi.fn(),
    sendQueuedNow: vi.fn(),
    reconcileSessionDraftAfterSend: vi.fn(),
    convergeSessionArchived: vi.fn(),
    cacheSessionDraft: vi.fn(),
    setSessionDraft: vi.fn(),
    updateSession: vi.fn(),
    setFastModeDefault: vi.fn(),
  },
  apiFetch: vi.fn(),
  capabilities: {
    can_chat: true,
    can_manage_instance: true,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  events: null as WorkbenchEventHandlers | null,
  bot: null as Bot | null,
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn() },
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../../lib/apiFetch', () => ({ apiFetch: (...args: unknown[]) => mocks.apiFetch(...args) }));
vi.mock('../../context/ApiContext', () => ({ useApi: () => mocks.api }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('../../context/WorkbenchInboxContext', () => ({ useWorkbenchInbox: () => mocks.inbox }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities }),
}));
vi.mock('../../context/ComposerBridgeContext', () => ({ useRegisterComposerTarget: vi.fn() }));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../context/BotsContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/BotsContext')>();
  return {
    ...actual,
    useBots: () => ({
      ...actual.useBots(),
      enabled: true,
      canManage: true,
      loaded: true,
      listed: true,
      bots: mocks.bot ? [mocks.bot] : [],
      botForSession: (id: string | null | undefined) => (mocks.bot && id === mocks.bot.session_id ? mocks.bot : undefined),
    }),
  };
});
vi.mock('../../lib/useIsDesktop', () => ({ isDesktopViewport: () => true, useIsDesktop: () => true }));
vi.mock('../../lib/useIosKeyboardInset', () => ({ useIosKeyboardInset: vi.fn() }));
vi.mock('../../lib/useFileDrop', () => ({ useFileDrop: () => ({ dragging: false, handlers: {} }) }));
vi.mock('../../lib/usePendingVaultRequests', () => ({ usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn() }) }));
vi.mock('./useSessionActions', () => ({
  useSessionActions: () => ({ actions: [], archiveDialog: null, requestArchive: () => {}, canArchive: false }),
}));
vi.mock('./ShowPageLaunchControl', () => ({ ShowPageLaunchControl: () => null }));
vi.mock('./useShowPageAnnotation', () => ({
  useShowPageAnnotation: () => ({
    state: { enabled: false, mode: 'smart' },
    setIframe: vi.fn(),
    handleIframeLoad: vi.fn(),
    handleShortcutKeyDown: vi.fn(),
    enable: vi.fn(),
    disable: vi.fn(),
    setMode: vi.fn(),
  }),
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: (props: {
    value: { model?: string | null; reasoning_effort?: string | null };
    speed?: SessionSpeed;
    disabled?: boolean;
  }) => (
    <div
      data-testid="route-picker"
      data-model={props.value.model ?? ''}
      data-effort={props.value.reasoning_effort ?? ''}
      data-speed={props.speed ?? ''}
      data-disabled={String(Boolean(props.disabled))}
    />
  ),
}));

vi.mock('./Composer', () => ({
  Composer: (props: ComposerProps) => <div data-testid="composer">{props.actions}</div>,
}));

import { ChatPage } from './ChatPage';

const runningState: SessionRuntimeState = {
  in_flight: true,
  foreground: 'running',
  native_turn_started: true,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const idleState: SessionRuntimeState = { ...runningState, in_flight: false, foreground: 'idle', native_turn_started: false };

const makeSession = (id: string, overrides: Partial<WorkbenchSession> = {}): WorkbenchSession => ({
  id,
  title: 'Partner',
  status: 'active',
  agent_name: id.replace(/^ses_/, ''),
  agent_backend: 'vibey',
  model: 'claude-opus-5-5',
  reasoning_effort: 'medium',
  speed: null,
  ...overrides,
} as WorkbenchSession);

const mountChat = (sessionId: string, initial: WorkbenchSession, turnState: SessionRuntimeState) => {
  mocks.api.getSessionBootstrap.mockResolvedValue({
    session: initial,
    capabilities: { can_chat: true },
    agents: [{ id: `agent-${sessionId}`, name: initial.agent_name, backend: 'vibey', model: initial.model } as VibeAgentBrief],
    default_agent_name: 'vibey',
    config: { ui: {} },
    messages: [],
    next_after_id: null,
    next_before_id: null,
    turn_state: turnState,
    queued: [],
    draft: { text: '', updated_at: null },
  });
  mocks.api.getTurnState.mockResolvedValue(turnState);
  mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
  return render(
    <MemoryRouter initialEntries={[`/chat/${sessionId}`]}>
      <Routes>
        <Route path="/chat/:sessionId" element={<ChatPage />} />
      </Routes>
    </MemoryRouter>,
  );
};

beforeEach(() => {
  for (const name of ['ResizeObserver', 'IntersectionObserver']) {
    vi.stubGlobal(name, class { observe() {} unobserve() {} disconnect() {} });
  }
  vi.clearAllMocks();
  setLocalSnapshotPrincipal('local');
  mocks.inbox = { unreadBySession: {}, markRead: vi.fn(async () => true) };
  mocks.api.connectWorkbenchEvents.mockImplementation((events: WorkbenchEventHandlers) => {
    mocks.events = events;
    return () => {};
  });
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
  mocks.api.getWorkbenchPrefs.mockResolvedValue({});
  mocks.api.listSessionMessages.mockReturnValue(new Promise(() => {}));
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.probeShowPageAccess.mockReturnValue(new Promise(() => {}));
  mocks.api.setFastModeDefault.mockResolvedValue({ ok: true });
  mocks.apiFetch.mockReturnValue(new Promise(() => {}));
});

afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  mocks.bot = null;
  mocks.events = null;
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

describe('ONE MODEL PER PARTNER on ChatPage', () => {
  it('settings -> chat: refreshes model, effort, and speed on server-shaped session.activity updated while a Turn runs', async () => {
    mocks.bot = {
      handle: 'cso', display_name: 'CSO', avatar: null, role: '', agent_name: 'cso', session_id: 'ses_cso',
      builtin: false, hide_details: false,
    } as Bot;
    let current = makeSession('ses_cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    mocks.api.getSession.mockImplementation(async () => current);

    mountChat('ses_cso', current, runningState);
    const picker = await screen.findByTestId('route-picker');
    expect(picker.getAttribute('data-model')).toBe('claude-opus-5-5');
    expect(picker.getAttribute('data-effort')).toBe('medium');
    expect(picker.getAttribute('data-speed')).toBe('');
    expect(picker.getAttribute('data-disabled')).toBe('false');

    const serverUpdated = () => ({
      event: 'updated',
      session_id: 'ses_cso',
      scope_id: null,
      title: current.title,
      visibility: 'foreground',
      pinned: false,
    });

    // Model changed in settings while a Turn is running
    current = { ...current, model: 'gpt-6-astra' };
    act(() => mocks.events?.onSessionActivity?.(serverUpdated() as never));
    await waitFor(() => expect(screen.getByTestId('route-picker').getAttribute('data-model')).toBe('gpt-6-astra'));

    // Effort-only change in settings
    current = { ...current, reasoning_effort: 'high' };
    act(() => mocks.events?.onSessionActivity?.(serverUpdated() as never));
    await waitFor(() => expect(screen.getByTestId('route-picker').getAttribute('data-effort')).toBe('high'));

    // Speed-only change in settings
    current = { ...current, speed: 'fast' };
    act(() => mocks.events?.onSessionActivity?.(serverUpdated() as never));
    await waitFor(() => expect(screen.getByTestId('route-picker').getAttribute('data-speed')).toBe('fast'));
  });

  it('refreshes the main partner chat picker on session.activity updated (with or without title)', async () => {
    mocks.bot = {
      handle: 'main', display_name: 'Vibey', avatar: null, role: '', agent_name: 'main', session_id: 'ses_main',
      builtin: true, hide_details: false,
    } as Bot;
    let current = makeSession('ses_main', { model: 'claude-opus-5-5', reasoning_effort: 'low', speed: null });
    mocks.api.getSession.mockImplementation(async () => current);

    mountChat('ses_main', current, idleState);
    await screen.findByTestId('route-picker');

    current = { ...current, model: 'claude-sonnet-5-6', reasoning_effort: 'high', speed: 'fast' };
    act(() => mocks.events?.onSessionActivity?.({
      event: 'updated',
      session_id: 'ses_main',
      scope_id: null,
      title: current.title,
      visibility: 'foreground',
      pinned: false,
    } as never));
    await waitFor(() => {
      const picker = screen.getByTestId('route-picker');
      expect(picker.getAttribute('data-model')).toBe('claude-sonnet-5-6');
      expect(picker.getAttribute('data-effort')).toBe('high');
      expect(picker.getAttribute('data-speed')).toBe('fast');
    });

    // Also resilient if a future updated event omits title.
    current = { ...current, model: 'gpt-6-astra' };
    act(() => mocks.events?.onSessionActivity?.({ event: 'updated', session_id: 'ses_main' } as never));
    await waitFor(() => expect(screen.getByTestId('route-picker').getAttribute('data-model')).toBe('gpt-6-astra'));
  });
});
