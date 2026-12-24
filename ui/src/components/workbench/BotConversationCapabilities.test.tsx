/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useEffect, type ComponentProps } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type { SessionRuntimeState, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import type { BotsState } from '../../context/BotsContext';
import { UnsavedChangesContext } from '../../context/unsavedChangesContext';
import { WorkbenchProjectsContext, type WorkbenchProjectsTree } from '../../context/WorkbenchProjectsContext';
import type { Bot } from '../../lib/bots';
import type { InstanceCapabilities } from '../../lib/sessionInfo';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import type { ComposerProps } from './Composer';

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
    listSessions: vi.fn(),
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
  },
  apiFetch: vi.fn(),
  capabilities: {
    is_instance_owner: false,
    can_read_instance: true,
    can_chat: false,
    can_manage_projects: false,
    can_manage_agents: false,
    can_manage_instance: false,
    can_manage_access_members: false,
    can_use_agents: false,
    can_use_skills: false,
    can_use_vault_secrets: false,
    can_use_show_pages: true,
    can_use_terminal_files: false,
    can_use_terminal: false,
    can_use_files: false,
    can_use_system: false,
    can_use_model_hub_reset_cards: false,
  } as InstanceCapabilities,
  bots: [] as Bot[],
  canManageBots: false,
  composer: null as ComposerProps | null,
  events: null as null | { onConnected?: () => void; onQueueUpdated?: (data: { session_id: string }) => void },
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn(), inboxSessions: [] as unknown[] },
  toast: { showToast: vi.fn() },
  windowManager: { focusedId: null, focusCanvas: vi.fn() },
  fileDrop: { dragging: false, handlers: {} },
  pendingVaultRequests: { requests: [] as unknown[], refresh: vi.fn() },
  t: (key: string, values?: Record<string, unknown>) => (values ? `${key}:${JSON.stringify(values)}` : key),
  auth: null as unknown as { capabilities: InstanceCapabilities },
  botsState: null as unknown as BotsState,
  botForSession: (id: string | null | undefined) => mocks.bots.find((b) => b.session_id === id),
  botForAgent: (name: string | null | undefined) => (mocks.canManageBots ? mocks.bots.find((b) => b.agent_name === name) : undefined),
  botForHandle: (handle: string | null | undefined) => mocks.bots.find((b) => b.handle === handle),
  displayName: (bot: Bot) => bot.display_name || 'Vibey',
  openProfile: vi.fn(),
  setHideDetails: vi.fn().mockResolvedValue(true),
  resetDialog: {
    moduleLoaded: false,
    mounts: 0,
    unmounts: 0,
    openStates: [] as boolean[],
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: mocks.t }),
  Trans: ({ i18nKey }: { i18nKey: string }) => <>{i18nKey}</>,
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => mocks.toast,
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => mocks.auth,
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: vi.fn(),
  useComposerInsertTarget: () => null,
}));

vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => mocks.windowManager,
}));

vi.mock('../../context/BotsContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/BotsContext')>();
  return {
    ...actual,
    useBots: (): BotsState => mocks.botsState,
  };
});

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => true,
  useIsDesktop: () => true,
}));

vi.mock('../../lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../../lib/useFileDrop', () => ({
  useFileDrop: () => mocks.fileDrop,
}));

vi.mock('../../lib/usePendingVaultRequests', () => ({
  usePendingVaultRequests: () => mocks.pendingVaultRequests,
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: () => <button type="button" data-testid="show-page-launch">show page</button>,
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: () => <div data-testid="route-picker" />,
  refreshFastModels: vi.fn(),
}));

vi.mock('./Composer', () => ({
  Composer: (props: ComposerProps) => {
    mocks.composer = props;
    return (
      <div data-testid="composer" data-has-stop={String(Boolean(props.onStop))}>
        {props.actions}
      </div>
    );
  },
}));

vi.mock('./ResetConversationDialog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ResetConversationDialog')>();
  mocks.resetDialog.moduleLoaded = true;
  function TrackedResetConversationDialog(props: ComponentProps<typeof actual.ResetConversationDialog>) {
    mocks.resetDialog.openStates.push(props.open);
    useEffect(() => {
      mocks.resetDialog.mounts += 1;
      return () => {
        mocks.resetDialog.unmounts += 1;
      };
    }, []);
    return <actual.ResetConversationDialog {...props} />;
  }
  return {
    ...actual,
    ResetConversationDialog: TrackedResetConversationDialog,
  };
});

import { ChatPage } from './ChatPage';

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});
vi.stubGlobal('IntersectionObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

const mainBot: Bot = {
  handle: 'main',
  display_name: '奶酪包',
  avatar: { kind: 'mascot' },
  role: '',
  agent_name: '',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const csoBot: Bot = {
  handle: 'cso',
  display_name: '首席安全官',
  avatar: null,
  role: '',
  agent_name: '',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: true,
};

const ownerCsoBot: Bot = { ...csoBot, role: 'Audits dependencies', agent_name: 'cso' };
const ownerMainBot: Bot = { ...mainBot, role: 'First point of contact', agent_name: 'main' };

const csoAgent: VibeAgentBrief = {
  id: 'agent_cso',
  name: 'cso',
  display_name: 'cso',
  description: 'Audits dependencies',
  backend: 'vibey',
  model: 'gpt-6-astra',
  reasoning_effort: 'high',
  enabled: true,
  archived: false,
  source: 'user',
  updated_at: '2026-12-08T00:00:00Z',
};

const idleTurn: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const runningTurn: SessionRuntimeState = {
  ...idleTurn,
  in_flight: true,
  foreground: 'running',
  native_turn_started: true,
};

const botSession = (overrides: Partial<WorkbenchSession> = {}): WorkbenchSession => ({
  id: 'ses_cso',
  scope_id: null,
  project_id: null,
  title: '首席安全官',
  agent_id: 'agent_cso',
  agent_name: 'cso',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gpt-6-astra',
  reasoning_effort: 'high',
  status: 'active',
  visibility: 'foreground',
  pinned: false,
  agent_status: 'idle',
  workdir: null,
  native_session_id: 'native_cso',
  created_at: '2026-12-08T00:00:00Z',
  updated_at: '2026-12-08T00:00:00Z',
  last_active_at: '2026-12-08T00:00:00Z',
  metadata: { kind: 'bot' },
  ...overrides,
});

const transcript: WorkbenchMessage[] = [
  {
    id: 'msg_1',
    scope_id: '',
    session_id: 'ses_cso',
    platform: 'avibe',
    author: 'user',
    type: 'user',
    source: 'web',
    author_id: 'local',
    author_name: null,
    native_message_id: null,
    text: '请同步给 @<bot:main> 确认一下',
    content: {
      text: '请同步给 @<bot:main> 确认一下',
      references: [{ kind: 'bot', handle: 'main', display_name: '奶酪包' }],
    },
    metadata: {},
    created_at: '2026-12-08T00:01:00Z',
    updated_at: '2026-12-08T00:01:00Z',
    delivered_at: null,
    read_at: null,
  },
  {
    id: 'msg_2',
    scope_id: '',
    session_id: 'ses_cso',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'web',
    author_id: 'agent_cso',
    author_name: 'cso',
    native_message_id: null,
    text: '依赖审计已完成，无高危项。',
    content: { text: '依赖审计已完成，无高危项。', quick_replies: ['继续发布'] },
    metadata: { author_backend: 'vibey' },
    created_at: '2026-12-08T00:02:00Z',
    updated_at: '2026-12-08T00:02:00Z',
    delivered_at: null,
    read_at: null,
  },
];

function setupCapability(level: 'viewer' | 'member' | 'owner', running = false) {
  const caps = capabilitiesFor(level);
  mocks.capabilities = caps;
  mocks.auth = { capabilities: caps };
  mocks.canManageBots = caps.is_instance_owner;
  mocks.bots = caps.is_instance_owner ? [ownerMainBot, ownerCsoBot] : [mainBot, csoBot];
  mocks.botsState = {
    enabled: true,
    canManage: mocks.canManageBots,
    loaded: true,
    listed: true,
    bots: mocks.bots,
    mainBot: mocks.bots.find((b) => b.builtin) ?? null,
    limit: mocks.canManageBots ? { count: 1, max: 8 } : null,
    atLimit: false,
    statusBySession: {},
    botForSession: mocks.botForSession,
    botForAgent: mocks.botForAgent,
    botForHandle: mocks.botForHandle,
    displayName: mocks.displayName,
    afterWrite: async () => undefined,
    holdOrder: () => () => undefined,
    openProfile: mocks.openProfile,
    profileRequest: null,
    closeProfile: () => undefined,
    setHideDetails: mocks.setHideDetails,
  };
  const session = botSession({ agent_status: running ? 'running' : 'idle' });
  mocks.api.getSession.mockResolvedValue(session);
  mocks.api.getSessionBootstrap.mockResolvedValue({
    session,
    capabilities: { can_chat: caps.can_chat },
    agents: caps.is_instance_owner ? [csoAgent] : [],
    default_agent_name: caps.is_instance_owner ? 'vibey' : null,
    config: { ui: { show_agent_activity: false, show_tool_calls: true } },
    messages: transcript,
    queued: [],
    next_after_id: null,
    next_before_id: null,
    draft: { text: '', updated_at: null },
    turn_state: running ? runningTurn : idleTurn,
  });
  mocks.api.getTurnState.mockResolvedValue(running ? runningTurn : idleTurn);
}

const projectsTree = {
  projects: [],
  projectsLoading: false,
  projectsLoaded: true,
  projectsError: null,
  isReorderingProjects: false,
  activate: () => () => undefined,
  refreshProjects: vi.fn(),
  sessionsOf: () => ({ sessions: [], loading: false, loaded: true, loadingMore: false, cursor: null, error: null }),
  isExpanded: () => false,
  toggleProject: vi.fn(),
  loadMoreSessions: vi.fn(),
  reorderProjects: vi.fn(),
  createProject: vi.fn(),
  updateProject: vi.fn(),
  deleteProject: vi.fn(),
  forkSession: vi.fn(),
  setSessionPinned: vi.fn(),
  archiveSession: vi.fn(),
  upsertSession: vi.fn(),
} as unknown as WorkbenchProjectsTree;

const unsavedChangesValue = { setRegistration: () => {}, authorizeRouteAction: () => null };

function renderBotChat() {
  return render(
    <UnsavedChangesContext.Provider value={unsavedChangesValue}>
      <WorkbenchProjectsContext.Provider value={projectsTree}>
        <MemoryRouter initialEntries={['/chat/ses_cso']}>
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatPage />} />
          </Routes>
        </MemoryRouter>
      </WorkbenchProjectsContext.Provider>
    </UnsavedChangesContext.Provider>,
  );
}

beforeEach(async () => {
  await clearLocalSnapshots();
  setLocalSnapshotPrincipal(null);
  vi.clearAllMocks();
  mocks.composer = null;
  mocks.events = null;
  mocks.resetDialog.mounts = 0;
  mocks.resetDialog.unmounts = 0;
  mocks.resetDialog.openStates = [];
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getWorkbenchPrefs.mockResolvedValue({ ok: true, background_work_banner_enabled: true });
  mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
  mocks.api.listSessionMessages.mockResolvedValue({ messages: transcript, next_after_id: null, next_before_id: null });
  mocks.api.probeShowPageAccess.mockResolvedValue({ status: 'denied', access: null });
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.connectWorkbenchEvents.mockImplementation((handlers) => {
    mocks.events = handlers;
    return () => {
      mocks.events = null;
    };
  });
});

afterEach(() => {
  cleanup();
});

describe('Bot conversation capabilities (reads only, reads and chats, owner)', () => {
  it('reads only: opens via deep link, reuses read-only Project Session state (no composer, no management actions, no raw agent label, mention chip links, no queue fetch)', async () => {
    setupCapability('viewer');
    renderBotChat();

    await screen.findByText('依赖审计已完成，无高危项。');
    const header = document.querySelector('[data-chat-header]')!;
    expect(header.textContent).toContain('首席安全官');

    // Same read-only state as a read-only Project Session: composer is omitted and quick replies are disabled.
    expect(screen.queryByTestId('composer')).toBeNull();
    const quickReply = screen.getByRole('button', { name: '继续发布' }) as HTMLButtonElement;
    expect(quickReply.disabled).toBe(true);

    // Header keeps Find only — no Edit profile, Hide details, Reset, or leaked Agent name.
    expect(header.textContent).not.toContain('newSession.defaultAgent');
    expect(header.textContent).not.toContain('cso');
    fireEvent.click(screen.getAllByRole('button', { name: 'workbench.sessionActions' })[0]);
    expect(await screen.findByText('chat.find.menuAction')).toBeTruthy();
    expect(screen.queryByText('bots.conversation.editProfile')).toBeNull();
    expect(screen.queryByText('bots.conversation.hideDetails')).toBeNull();
    expect(screen.queryByText('bots.conversation.reset')).toBeNull();

    // #5020 mention chip resolves from the readable roster and links to the Bot's conversation.
    const chip = document.querySelector<HTMLAnchorElement>('[data-bot-mention="main"]');
    expect(chip).toBeTruthy();
    expect(chip?.getAttribute('href')).toBe('/chat/ses_main');

    // SSE queue/reconnect events never hit GET /api/sessions/<id>/queue for a read-only reader.
    act(() => {
      mocks.events?.onQueueUpdated?.({ session_id: 'ses_cso' });
      mocks.events?.onConnected?.();
    });
    expect(mocks.api.listSessionQueue).not.toHaveBeenCalled();
  });

  it('reads and chats: renders composer with @ Bot candidates, hides route picker, Stop, and Bot management actions', async () => {
    setupCapability('member', true);
    renderBotChat();

    await screen.findByText('依赖审计已完成，无高危项。');
    const composer = screen.getByTestId('composer');
    expect(composer).toBeTruthy();
    // Stop/cancel and PATCH route are owner-only for Bot sessions.
    expect(composer.getAttribute('data-has-stop')).toBe('false');
    expect(screen.queryByTestId('route-picker')).toBeNull();

    // Header keeps Find only — no Edit profile, Hide details, or Reset.
    fireEvent.click(screen.getAllByRole('button', { name: 'workbench.sessionActions' })[0]);
    expect(await screen.findByText('chat.find.menuAction')).toBeTruthy();
    expect(screen.queryByText('bots.conversation.editProfile')).toBeNull();
    expect(screen.queryByText('bots.conversation.hideDetails')).toBeNull();
    expect(screen.queryByText('bots.conversation.reset')).toBeNull();

    // @ candidates include visible Bots from the readable roster.
    const candidates = await mocks.composer!.onSearchAgents!('');
    expect(candidates.map((item) => (item.kind === 'bot' ? item.handle : item.name))).toEqual(['main', 'cso']);
  });

  it('owner: retains full composer, route picker, Stop, and Bot management menu (Edit profile, Hide details, Reset)', async () => {
    setupCapability('owner', true);
    renderBotChat();

    await screen.findByText('依赖审计已完成，无高危项。');
    const composer = screen.getByTestId('composer');
    expect(composer.getAttribute('data-has-stop')).toBe('true');
    expect(screen.getByTestId('route-picker')).toBeTruthy();

    fireEvent.click(screen.getAllByRole('button', { name: 'workbench.sessionActions' })[0]);
    expect(await screen.findByText('chat.find.menuAction')).toBeTruthy();
    expect(screen.getByText('bots.conversation.editProfile')).toBeTruthy();
    expect(screen.getByText('bots.conversation.hideDetails')).toBeTruthy();
    expect(screen.getByText('bots.conversation.reset')).toBeTruthy();
  });

  it('owner: keeps ResetConversationDialog dormant until opened and mounted with open=false on close for Radix exit animation', async () => {
    setupCapability('owner', true);
    renderBotChat();

    await screen.findByText('依赖审计已完成，无高危项。');
    // Dormant before first open: lazy dialog is not mounted.
    expect(mocks.resetDialog.mounts).toBe(0);

    // Hover/focus on the ⋯ trigger preloads the chunk without mounting the dialog.
    const menuTrigger = screen.getAllByRole('button', { name: 'workbench.sessionActions' })[0];
    fireEvent.mouseEnter(menuTrigger);
    await waitFor(() => {
      expect(mocks.resetDialog.moduleLoaded).toBe(true);
    }, { timeout: 5_000 });
    // Drain the lazyPage preload `.then()` microtasks so the preloaded component
    // is cached before verifying dormancy and opening inside an awaited act.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(mocks.resetDialog.mounts).toBe(0);

    fireEvent.click(menuTrigger);
    const resetItem = await screen.findByText('bots.conversation.reset');
    await act(async () => {
      fireEvent.click(resetItem);
    });

    const cancelButton = await screen.findByRole('button', { name: 'common.cancel' });
    expect(mocks.resetDialog.mounts).toBe(1);
    expect(mocks.resetDialog.unmounts).toBe(0);
    expect(mocks.resetDialog.openStates[mocks.resetDialog.openStates.length - 1]).toBe(true);

    // Closing via Cancel flips open=false while keeping the dialog mounted so Radix plays its M6 exit.
    fireEvent.click(cancelButton);
    await waitFor(() => {
      expect(mocks.resetDialog.openStates[mocks.resetDialog.openStates.length - 1]).toBe(false);
    });
    expect(mocks.resetDialog.unmounts).toBe(0);
  });
});
