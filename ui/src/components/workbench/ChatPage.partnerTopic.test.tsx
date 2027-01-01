/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BrowserRouter, Link, MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import type { InboxSession, SessionRuntimeState, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import type { Bot } from '../../lib/bots';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';

// A topic with a partner (`visibility: 'topic'`): the partner answers here and works in its
// own main chat. So the page offers what writing to it needs, and nothing that acts on a
// run this chat does not have.

const mocks = vi.hoisted(() => ({
  api: {
    cancelSession: vi.fn(),
    createSession: vi.fn(async () => ({ id: 'top_new_asked', visibility: 'topic', partner: 'cso', metadata: { opened_empty_by: 'local' } })),
    discardEmptySession: vi.fn(async () => ({ ok: true, deleted: true })),
    forkSession: vi.fn(),
    removeQueuedMessage: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    getCachedSessionDraft: vi.fn(),
    getSession: vi.fn(),
    getSessionActivity: vi.fn(),
    getSessionActivityGroup: vi.fn(),
    getSessionBootstrap: vi.fn(),
    getTurnState: vi.fn(),
    getWorkbenchPrefs: vi.fn(),
    listSessionMessages: vi.fn(),
    listVibeAgents: vi.fn(async () => ({ agents: [], default_agent_name: null })),
    listSessionQueue: vi.fn(),
    listSessions: vi.fn(),
    waitForAgentActivityConfigMutations: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    ensureShowPage: vi.fn(),
    restoreSession: vi.fn(),
    recoverSessionDraftAfterRejectedSend: vi.fn(),
    sendQueuedNow: vi.fn(),
    reconcileSessionDraftAfterSend: vi.fn(),
    convergeSessionArchived: vi.fn(),
    cacheSessionDraft: vi.fn(),
    setSessionDraft: vi.fn(),
  },
  apiFetch: vi.fn(),
  dropDisabled: undefined as boolean | undefined,
  insertTarget: undefined as unknown,
  canManageBots: true,
  sessionActions: [] as object[],
  onArchived: (() => {}) as (sessionId: string) => void,
  botsListed: true,
  partnerStatus: {} as Record<string, 'running' | 'idle'>,
  vaultRequests: {} as Record<string, unknown[]>,
  refreshRequests: vi.fn(),
  askInNew: null as null | ((text: string) => void),
  topicListEnabled: true,
  topicSearch: vi.fn(),
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  composerMounts: 0,
  routePicker: null as null | { onChange: (changes: Record<string, unknown>) => void },
  events: null as null | {
    onConnected: () => void;
    onBotsChanged: (data: { handle?: string; order_only?: boolean }) => void;
    onProjectsChanged?: () => void;
    onMessageNew: (message: WorkbenchMessage) => void;
    onMessageUpdated: (message: WorkbenchMessage) => void;
    onQueueUpdated: (data: { session_id: string }) => void;
    onSessionActivity: (data: { session_id: string; event: string; [key: string]: unknown }) => void;
    onSessionStatus: (data: { session_id: string; agent_status: string }) => void;
    onTurnStart: (data: { session_id: string }) => void;
    onTurnEnd: (data: { session_id: string }) => void;
  },
  composer: null as ComposerProps | null,
  bot: null as Bot | null,
  inbox: { unreadBySession: {} as Record<string, number>, inboxSessions: [] as InboxSession[], markRead: vi.fn() },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities }),
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: (target: unknown) => { mocks.insertTarget = target; },
}));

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
      loaded: true,
      listed: mocks.botsListed,
      canManage: mocks.canManageBots,
      statusBySession: mocks.partnerStatus,
      bots: mocks.bot ? [mocks.bot] : [],
      displayName: (one: Bot) => one.display_name,
      botForHandle: (handle: string | null | undefined) => (mocks.bot && handle === mocks.bot.handle ? mocks.bot : undefined),
      botForSession: (id: string | null | undefined) => (mocks.bot && id === mocks.bot.session_id ? mocks.bot : undefined),
    }),
  };
});

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => false,
  useIsDesktop: () => false,
}));

vi.mock('../../lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../../lib/useFileDrop', () => ({
  useFileDrop: (_drop: unknown, options: { disabled: boolean }) => { mocks.dropDisabled = options.disabled; return { dragging: false, handlers: {} }; },
}));

vi.mock('../../lib/usePendingVaultRequests', () => ({
  usePendingVaultRequests: (room: string) => ({ requests: mocks.vaultRequests[room] ?? [], refresh: mocks.refreshRequests }),
}));

// The session actions menu lists what the page says is writable.
vi.mock('./useSessionActions', () => ({
  useSessionActions: ({ onArchived }: { onArchived: (sessionId: string) => void }) => {
    mocks.onArchived = onArchived;
    return { actions: mocks.sessionActions, archiveDialog: null, requestArchive: () => {}, canArchive: false };
  },
}));

vi.mock('./SelectionQuoteToolbar', () => ({
  SelectionQuoteToolbar: ({ onAskInNew, newTopic }: { onAskInNew?: (text: string) => void; newTopic?: boolean }) => {
    mocks.askInNew = onAskInNew ?? null;
    return onAskInNew ? <span>{newTopic ? 'ask in a new topic' : 'ask in a new session'}</span> : null;
  },
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: ({ onToggle, showPageMode }: { onToggle?: () => void; showPageMode?: boolean }) => (
    <button type="button" data-testid="show-page-launch" data-open={String(Boolean(showPageMode))} onClick={onToggle}>
      show page
    </button>
  ),
}));

vi.mock('./ShowPageAnnotateControl', () => ({
  ShowPageAnnotateControl: () => <button type="button" data-testid="show-page-annotate">annotate</button>,
}));

vi.mock('./ShowPageShareControl', () => ({
  ShowPageShareControl: () => <button type="button" data-testid="show-page-share">share</button>,
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: (props: {
    value: { agent_name: string | null; model: string | null };
    agents: Array<{ name: string }>;
    disabled?: boolean;
    onChange: (changes: Record<string, unknown>) => void;
  }) => {
    mocks.routePicker = props;
    return (
      <div
        data-testid="route-picker"
        data-route={`${props.value.agent_name}/${props.value.model}`}
        data-agents={props.agents.map((choice) => choice.name).join(',')}
        data-disabled={String(Boolean(props.disabled))}
      />
    );
  },
}));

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

// The real composer is covered on its own (Composer.draftReseed.test.tsx); here it
// records how often it mounted, which draft it was handed, and renders the
// actions row (the route picker) the page gives it.
vi.mock('./Composer', async () => {
  const { useState } = await import('react');
  return {
    Composer: (props: ComposerProps) => {
      mocks.composer = props;
      const [instance] = useState(() => {
        mocks.composerMounts += 1;
        return mocks.composerMounts;
      });
      return (
        <div
          data-testid="composer"
          data-disabled={String(Boolean(props.disabled))}
          data-instance={instance}
          data-draft={props.initialDraft ?? ''}
        >
          <textarea aria-label="draft" />
          {props.actions}
        </div>
      );
    },
  };
});

import { ChatPage } from './ChatPage';
import { forgetLocalSnapshots } from '../../lib/localSnapshots';
import { NO_TOPIC_LIST, TopicListContext, TopicListSearchContext, type TopicListStore } from '../../lib/topicList/useTopicList';

const TOPIC = 'topk7m2x9qf4c';
const cso = {
  handle: 'cso', display_name: 'Security', avatar: null, role: '', agent_name: 'cso', session_id: 'ses_cso',
  builtin: false, hide_details: false,
} as Bot;
const state = (foreground: 'running' | 'idle', jobs: object[] = []): SessionRuntimeState => ({
  in_flight: foreground === 'running',
  foreground,
  native_turn_started: foreground === 'running',
  pending_input_count: 0,
  background_activities: jobs,
  pending_activity_output_count: 0,
  connection: 'connected',
} as unknown as SessionRuntimeState);
const message = (id: string, session: string, fields: Partial<WorkbenchMessage>) => ({
  id, scope_id: null, session_id: session, platform: 'avibe', author: 'agent', type: 'result', source: 'agent',
  author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null,
  text: '', content: {}, metadata: {}, created_at: '2026-12-25T01:00:00Z', updated_at: '2026-12-25T01:00:00Z',
  delivered_at: '2026-12-25T01:00:00Z', read_at: null, ...fields,
} as WorkbenchMessage);

const Address = () => {
  const { pathname, search } = useLocation();
  return <><output data-testid="address">{pathname + search}</output><Link to="/elsewhere">on</Link></>;
};

const mount = (session: Partial<WorkbenchSession> & { id: string }, messages: WorkbenchMessage[], foreground: 'running' | 'idle' = 'idle', jobs: object[] = [], ui: object = {}, page: object = {}, search = '') => {
  const row = {
    title: 'Audit', status: 'active', project_id: null, agent_name: null, agent_backend: null, pinned: false, metadata: {}, ...session,
  } as WorkbenchSession;
  mocks.api.getSessionBootstrap.mockResolvedValue({
    session: row,
    capabilities: { can_chat: true },
    agents: [{ id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief],
    default_agent_name: 'vibey',
    config: { ui },
    messages,
    next_after_id: null,
    next_before_id: null,
    turn_state: state(foreground, jobs),
    queued: [],
    draft: { text: '', updated_at: null },
    ...page,
  });
  mocks.api.getTurnState.mockResolvedValue(state(foreground, jobs));
  let topicListValue: TopicListStore = NO_TOPIC_LIST;
  const tree = () => (
    <TopicListSearchContext.Provider value={mocks.topicSearch}>
      <TopicListContext.Provider value={topicListValue}>
        <MemoryRouter initialEntries={[`/chat/${session.id}${search}`]}>
          <Routes>
            <Route path="/chat/top_new_asked" element={<Address />} />
            <Route path="/chat/:sessionId" element={<ChatPage />} />
            <Route path="*" element={<Address />} />
          </Routes>
        </MemoryRouter>
      </TopicListContext.Provider>
    </TopicListSearchContext.Provider>
  );
  const view = render(tree());
  return {
    ...view,
    again: () => view.rerender(tree()),
    publishTopicList: (next: TopicListStore) => {
      topicListValue = next;
      view.rerender(tree());
    },
  };
};
const topic = { id: TOPIC, visibility: 'topic' as const, partner: 'cso', person_id: 'ses_cso' };

beforeEach(() => {
  for (const name of ['ResizeObserver', 'IntersectionObserver']) {
    vi.stubGlobal(name, class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  }
  // jsdom has neither, and a jump to a message uses both.
  vi.stubGlobal('CSS', { escape: (value: string) => value });
  HTMLElement.prototype.scrollIntoView = () => {};
  vi.clearAllMocks();
  mocks.composer = null;
  mocks.bot = cso;
  setLocalSnapshotPrincipal('local');
  mocks.inbox = { unreadBySession: {}, inboxSessions: [], markRead: vi.fn(async () => true) };
  mocks.api.connectWorkbenchEvents.mockImplementation((events) => {
    mocks.events = events;
    return () => {};
  });
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getSession.mockReturnValue(new Promise(() => {}));
  mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
  mocks.api.getWorkbenchPrefs.mockResolvedValue({});
  mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
  mocks.api.listSessionMessages.mockReturnValue(new Promise(() => {}));
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.probeShowPageAccess.mockReturnValue(new Promise(() => {}));
  mocks.apiFetch.mockReturnValue(new Promise(() => {}));
});

afterEach(async () => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  mocks.bot = null;
  mocks.canManageBots = true;
  mocks.botsListed = true;
  mocks.partnerStatus = {};
  mocks.vaultRequests = {};
  mocks.topicListEnabled = true;
  mocks.capabilities.can_use_vault_secrets = false;
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

/** Whether 急停 stands in the ⋯, which it leaves as it was. */
const offersStop = () => {
  openMenu();
  const offered = screen.queryByText('chat.stopNow') !== null;
  openMenu();
  return offered;
};
const openMenu = () => fireEvent.click(screen.getAllByRole('button', { name: 'workbench.sessionActions' })[0]);

describe('a topic with a partner', () => {
  it('stops the partner from its menu while it works, here or in another room', async () => {
    mocks.api.cancelSession.mockResolvedValue({ ok: true });
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    await screen.findByText('I looked.');
    openMenu();
    const entries = [...screen.getByText('chat.stopNow').closest('[role="group"]')!.querySelectorAll('button')];
    expect(entries.map((entry) => entry.textContent)).toEqual([
      expect.stringContaining('chat.find.menuAction'),
      'bots.conversation.editProfile', 'bots.conversation.reset', 'chat.stopNow',
    ]);
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'chat.stopNow' })); });
    // The server knows who works for this room.
    expect(mocks.api.cancelSession).toHaveBeenCalledExactlyOnceWith(TOPIC);
    // The menu closes: there was no question to answer.
    expect(screen.queryByText('chat.stopNow')).toBeNull();
  });

  it('is ended from the first entry of its menu', async () => {
    const entry = { icon: () => null, onSelect: vi.fn() };
    mocks.sessionActions = [{ ...entry, id: 'end', group: 'end', label: 'topics.menu.end' }, { ...entry, id: 'pin', group: 'organize', label: 'pin' }];
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    openMenu();
    mocks.sessionActions = [];
    const [first] = screen.getByText('chat.find.menuAction').closest('[role="group"]')!.querySelectorAll('button');
    expect(first.textContent).toContain('topics.menu.end');
  });

  it('goes back once it is ended, unless he has gone on meanwhile', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    act(() => mocks.onArchived('topanother222'));
    expect(screen.queryByTestId('address')).toBeNull();
    const ended = mocks.onArchived;
    act(() => ended(TOPIC));
    expect(screen.getByTestId('address').textContent).not.toContain(TOPIC);
    fireEvent.click(screen.getByText('on'));
    act(() => ended(TOPIC));
    expect(screen.getByTestId('address').textContent).toBe('/elsewhere');
  });

  it('has no 急停 while the partner rests', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    openMenu();
    expect(screen.queryByText('chat.stopNow')).toBeNull();
  });

  it('names the partner and offers its model to who manages it, also while it works', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    await screen.findByText('I looked.');

    expect(mocks.composer).toMatchObject({ disabled: false });
    expect(mocks.composer!.voiceTarget).toMatchObject({ name: 'Security' });
    expect(screen.getByTestId('route-picker')).toBeTruthy();
    expect(screen.getByTestId('show-page-launch')).toBeTruthy();
  });

  it('shows what he sends in the transcript at once while the partner works, never in a queue', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    await screen.findByText('I looked.');

    act(() => { void mocks.composer!.onSend('And the old tokens?', [], [], undefined); });
    expect((await screen.findByText('And the old tokens?')).closest('[data-message-id]')).toBeTruthy();
    expect(document.querySelector('[data-queue-batch]')).toBeNull();
    const [url, init] = mocks.apiFetch.mock.calls.find(([address]) => String(address).endsWith('/messages'))!;
    expect(url).toBe(`/api/sessions/${TOPIC}/messages`);
    expect(JSON.parse((init as { body: string }).body).text).toBe('And the old tokens?');
  });

  it('takes a file dropped anywhere on the page, and a reference to another chat', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    await waitFor(() => expect(mocks.dropDisabled).toBe(false));
    expect(mocks.insertTarget).toMatchObject({ sessionId: TOPIC });
  });

  it.each([
    ['bot_unavailable', 'topics.partnerGoneUnsent'],
    ['unsupported_content', 'errors.unsupported_content'],
  ])('says in words, not in the code %s, that nothing was sent', async (code, sentence) => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    mocks.apiFetch.mockResolvedValue(new Response(JSON.stringify({ code }), { status: 409 }));
    await act(async () => { await mocks.composer!.onSend('And the old tokens?', [], [], undefined); });
    expect(await screen.findByText(sentence)).toBeTruthy();
    expect(screen.queryByText(code)).toBeNull();
  });

  it('stands under its title and the name of the partner, the title renames it and the menu stands behind it', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    const header = document.querySelector('[data-chat-header]')!;
    expect([...header.querySelectorAll('button')].map((button) => button.textContent)).toEqual(['', 'AuditSecurity', '', 'show page', '']);
    fireEvent.click(screen.getByRole('button', { name: /Audit/ }));
    expect((header.querySelector('input') as HTMLInputElement).value).toBe('Audit');
  });

  it.each([
    ['its main chat', { id: 'ses_cso', visibility: 'foreground' as const }, true],
    ['a topic', topic, false],
  ])('says in %s alone that the partner works, and on what', async (_name, session, told) => {
    const job = { id: 'job', backend: 'vibey', kind: 'command', description: 'Build', started_at: '2026-12-25T01:00:00Z', status: 'running' };
    const { container } = mount(session, [message('m1', session.id, { text: 'I looked.' })], 'running', [job]);
    await screen.findByText('I looked.');
    await waitFor(() => expect(mocks.api.getWorkbenchPrefs).toHaveBeenCalled());
    await act(async () => {});
    expect(container.querySelector('.vr-typing-dot') !== null).toBe(told);
    expect(mocks.composer!.busy).toBe(told);
    expect(screen.queryByText(/chat\.activities\.running/) !== null).toBe(told);
    openMenu();
    expect(screen.queryByText('bots.conversation.hideDetails') !== null).toBe(told);
    expect(screen.getByText('chat.stopNow')).toBeTruthy();
  });

  it.each([
    ['its main chat', { id: 'ses_cso', visibility: 'foreground' as const }],
    ['a topic', topic],
  ])('reads %s again, counted the other way, when "Hide details" is turned', async (_name, session) => {
    const report = message('r1', session.id, { author: 'harness', source: 'harness', type: 'harness', text: 'Watch finished.' });
    const said = message('m1', session.id, { text: 'I looked.' });
    const page = (hidden: boolean) => ({
      messages: hidden ? [said] : [said, report], details_hidden: hidden, next_after_id: null, next_before_id: null,
    });
    mocks.bot = { ...cso, hide_details: true };
    const view = mount(session, [said], 'idle', [], {}, { details_hidden: true });
    await screen.findByText('I looked.');
    const drawn = () => view.container.querySelector('[data-harness-members~="r1"], [data-message-id="r1"]');
    // What comes live is not held where it is not drawn, so it pushes nothing out of the window.
    act(() => mocks.events!.onMessageNew!(report));
    await act(async () => {});
    expect(mocks.api.listSessionMessages).not.toHaveBeenCalled();

    let answer!: (page: object) => void;
    mocks.api.listSessionMessages.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    mocks.bot = { ...cso, hide_details: false };
    await act(async () => view.again());
    expect(drawn()).toBeNull();
    await act(async () => answer(page(false)));
    expect(drawn()).toBeTruthy();

    mocks.api.listSessionMessages.mockResolvedValue(page(true));
    mocks.bot = { ...cso, hide_details: true };
    await act(async () => view.again());
    expect(drawn()).toBeNull();
    expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(2);
    expect(screen.getByText('I looked.')).toBeTruthy();
  });

  /** The requests for a part of the history, answered one by one. */
  const history = () => {
    const asked: { params: { aroundId?: string; beforeId?: string; tail?: boolean }; answer: (page: object) => Promise<void> }[] = [];
    mocks.api.listSessionMessages.mockImplementation((_id: string, params: object) => new Promise((resolve) => {
      asked.push({ params, answer: (page) => act(async () => resolve({ next_after_id: null, next_before_id: null, ...page })) });
    }));
    return asked;
  };
  const shown = () => [...document.querySelectorAll<HTMLElement>('[data-message-id]')].map((row) => row.dataset.messageId);

  it('does not mix the page before the last one into the window of a link', async () => {
    const said = (id: string) => message(id, 'ses_cso', { text: id });
    const asked = history();
    for (const side of ['clientHeight', 'scrollHeight'] as const) vi.spyOn(HTMLElement.prototype, side, 'get').mockReturnValue(800);
    mount({ id: 'ses_cso', visibility: 'foreground' }, [said('m9')], 'idle', [], {}, { next_before_id: 'm9' }, '?msg=m2');
    await screen.findByText('m9');
    await waitFor(() => expect(asked).toHaveLength(1));
    expect(asked[0].params.aroundId).toBe('m2'); // The screen is not full, but the link comes first.
    fireEvent.wheel(screen.getByTestId('chat-transcript'), { deltaY: -100 }); // He scrolls up meanwhile.
    await waitFor(() => expect(asked).toHaveLength(2));
    expect(asked[1].params.beforeId).toBe('m9');

    await asked[0].answer({ messages: [said('m1'), said('m2'), said('m3')], next_after_id: 'm3' });
    await asked[1].answer({ messages: [said('m8')], next_before_id: 'm8' });
    await act(() => new Promise((done) => { setTimeout(done, 600); })); // Rows go in above him only once the chat is at rest.
    expect(shown()).toEqual(['m1', 'm2', 'm3']);
  });

  it('takes the Retry of a failure away when a report comes that it does not draw', async () => {
    const failed = message('n1', 'ses_cso', { type: 'notify', text: 'It failed.', metadata: { event: 'backend_failure', failure_id: 'f1', turn_id: 't1' } });
    mocks.bot = { ...cso, hide_details: true };
    mount({ id: 'ses_cso', visibility: 'foreground' }, [failed], 'idle', [], {}, { details_hidden: true, last_detail_at: null });
    const retry = () => screen.getByRole('button', { name: 'common.retry' }) as HTMLButtonElement;
    await waitFor(() => expect(retry().disabled).toBe(false));
    act(() => mocks.events!.onMessageNew!(message('r1', 'ses_cso', {
      author: 'harness', source: 'harness', type: 'harness', created_at: '2026-12-25T02:00:00Z', delivered_at: '2026-12-25T02:00:00Z',
    })));
    expect(retry().disabled).toBe(true);
    expect(shown()).toEqual(['n1']);
  });

  it('takes it away too when the report came while the stream was cut', async () => {
    const failed = message('n1', 'ses_cso', { type: 'notify', text: 'It failed.', metadata: { event: 'backend_failure', failure_id: 'f1', turn_id: 't1' } });
    const asked = history();
    mocks.bot = { ...cso, hide_details: true };
    mount({ id: 'ses_cso', visibility: 'foreground' }, [failed], 'idle', [], {}, { details_hidden: true, last_detail_at: null });
    const retry = () => screen.getByRole('button', { name: 'common.retry' }) as HTMLButtonElement;
    await waitFor(() => expect(retry().disabled).toBe(false));
    act(() => mocks.events!.onConnected());
    await waitFor(() => expect(asked).toHaveLength(1));
    await asked[0].answer({ messages: [failed], details_hidden: true, last_detail_at: '2026-12-25T02:00:00Z' });
    expect(retry().disabled).toBe(true);
    // An answer that went out before it does not bring it back.
    act(() => mocks.events!.onConnected());
    await waitFor(() => expect(asked).toHaveLength(2));
    await asked[1].answer({ messages: [failed], details_hidden: true, last_detail_at: '2026-12-25T00:30:00Z' });
    expect(retry().disabled).toBe(true);
  });

  it('reads again a chat that holds nothing but reports, each time "Hide details" is turned', async () => {
    const report = message('r1', 'ses_cso', { author: 'harness', source: 'harness', type: 'harness', text: 'Watch finished.' });
    const asked = history();
    const view = mount({ id: 'ses_cso', visibility: 'foreground' }, [report], 'idle', [], {}, { details_hidden: false });
    await waitFor(() => expect(shown()).toEqual(['r1']));
    mocks.bot = { ...cso, hide_details: true };
    await act(async () => view.again());
    await asked[0].answer({ messages: [], details_hidden: true });
    expect(shown()).toEqual([]);
    // One that comes now is not held, so turning it back has to read it.
    const later = { ...report, id: 'r2', created_at: '2026-12-25T02:00:00Z' };
    act(() => mocks.events!.onMessageNew!(later));
    mocks.bot = { ...cso, hide_details: false };
    await act(async () => view.again());
    expect(asked).toHaveLength(2);
    await asked[1].answer({ messages: [report, later], details_hidden: false });
    expect(document.querySelector('[data-harness-members~="r2"], [data-message-id="r2"]')).toBeTruthy();
  });

  it('reads again where he is when "Hide details" is turned while he reads further up', async () => {
    const said = (id: string) => message(id, 'ses_cso', { text: id });
    const report = message('r1', 'ses_cso', { author: 'harness', source: 'harness', type: 'harness', text: 'Watch finished.' });
    const asked = history();
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(4000);
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const bottom = this.dataset.messageId === 'm1' ? -10 : 100;
      return { top: 0, bottom: this.dataset.messageId ? bottom : 800, height: 100 } as DOMRect;
    });
    mocks.bot = { ...cso, hide_details: true };
    const view = mount(
      { id: 'ses_cso', visibility: 'foreground' }, [said('m1'), said('m2'), said('m3')], 'idle', [], {}, { details_hidden: true },
    );
    await screen.findByText('m3');
    const scroller = screen.getByTestId('chat-transcript');
    fireEvent.wheel(scroller, { deltaY: -100 });
    scroller.scrollTop = 500;
    fireEvent.scroll(scroller);

    mocks.bot = { ...cso, hide_details: false };
    await act(async () => view.again());
    expect(asked.map((one) => one.params)).toEqual([{ aroundId: 'm2', cache: false }]);
    // What a form hangs on changes with the rows, so the requests are asked for after them.
    expect(mocks.refreshRequests).not.toHaveBeenCalled();
    await asked[0].answer({ messages: [said('m1'), report, said('m2')], details_hidden: false, next_after_id: 'm2' });
    expect(mocks.refreshRequests).toHaveBeenCalledTimes(1);
    expect(shown()).toEqual(['m1', 'r1', 'm2']);

    // Now it is an older window. He stands at the report, which goes: the next one that stays is where he is.
    mocks.bot = { ...cso, hide_details: true };
    await act(async () => view.again());
    expect(asked[1].params).toEqual({ aroundId: 'm2', cache: false });
    await asked[1].answer({ messages: [said('m1'), said('m2')], details_hidden: true, next_after_id: 'm2' });
    expect(shown()).toEqual(['m1', 'm2']);
    expect(asked).toHaveLength(2);
  });

  it('shows the steps in its main chat also before a word was said there', async () => {
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [{
      id: 'topic:g1', anchor_message_id: null, anchor_position: 'after', open: false, status: 'done', steps: 3, duration_ms: 2000,
    }] });
    const { container } = mount({ id: 'ses_cso', visibility: 'foreground' }, [], 'idle', [], { show_agent_activity: true });
    await waitFor(() => expect(container.textContent).toContain('chat.agentActivity.steps'));
    expect(screen.queryByText('bots.conversation.emptyTitle')).toBeNull();
  });

  it('holds the place of the model picker while the partners are still being read', async () => {
    mocks.bot = null;
    mocks.botsListed = false;
    const { container } = mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(container.querySelector('[data-route-picker-skeleton]')).toBeTruthy();
    cleanup();

    mocks.botsListed = true;  // Read, and this one is gone.
    const gone = mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(gone.container.querySelector('[data-route-picker-skeleton]')).toBeNull();
    expect(screen.queryByTestId('route-picker')).toBeNull();
  });

  it('leads by the face of the partner to its main chat, while there is such a partner', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    const face = screen.getByRole('link', { name: 'Security', description: 'bots.openConversation' });
    expect(face.getAttribute('href')).toBe('/chat/ses_cso');
    cleanup();

    mocks.bot = null;
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    expect(await screen.findByRole('img', { name: 'cso' })).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it.each([
    ['a topic', topic, null],
    ['a topic in a Project', { ...topic, project_id: 'p1' }, 'p1'],
  ])('asks about a passage in a new topic with the same partner, from %s', async (_name, session, projectId) => {
    await forgetLocalSnapshots();
    mocks.api.createSession.mockClear();
    mocks.api.cacheSessionDraft.mockClear();
    mount(session, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(screen.getByText('ask in a new topic')).toBeTruthy();
    await act(async () => { mocks.askInNew!('the old tokens'); });
    await waitFor(() => expect(screen.getByTestId('address').textContent).toBe('/chat/top_new_asked'));
    expect(mocks.api.createSession).toHaveBeenCalledWith(
      { partner: 'cso', project_id: projectId, reuse_empty: true },
      { quiet: true },
    );
    expect(mocks.api.cacheSessionDraft).toHaveBeenCalledWith('top_new_asked', '"the old tokens" ');
    expect(mocks.api.forkSession).not.toHaveBeenCalled();
  });

  it('resets the partner from a topic, and says that it forgets all its topics', async () => {
    mocks.apiFetch.mockResolvedValue(new Response(JSON.stringify({
      ok: true, session_id: TOPIC, message_id: 'line', reset_at: '2026-12-25T02:00:00Z',
    }), { status: 200 }));
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    openMenu();
    fireEvent.click(screen.getByRole('button', { name: 'bots.conversation.reset' }));
    expect(await screen.findByText('bots.conversation.resetConfirmBodyTopics')).toBeTruthy();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'bots.conversation.resetConfirmAction' })); });
    expect(mocks.apiFetch.mock.calls.some(([url]) => url === `/api/sessions/${TOPIC}/reset`)).toBe(true);
    await waitFor(() => expect(document.querySelector('[data-conversation-reset]')).toBeTruthy());
  });

  it('shows what the partner asked for here: an approval, and a browser tab it holds', async () => {
    mocks.capabilities.can_use_vault_secrets = true;
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    mocks.vaultRequests = { [TOPIC]: [{
      id: 'vreq_1', request_type: 'access', secret_name: 'GITHUB_TOKEN', status: 'pending', requester: { session_id: 'ses_cso' },
      card: { request_type: 'access', secret_names: ['GITHUB_TOKEN'] }, session: { id: TOPIC },
    }] };
    mocks.apiFetch.mockImplementation((url: string) => (url === `/api/sessions/${TOPIC}/browser-handovers`
      ? Promise.resolve(new Response(JSON.stringify({ handovers: [{ hold_id: 'h1', online: true, waiting_for_user: false }] }), { status: 200 }))
      : new Promise(() => {})));
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(await screen.findByText('chat.browserHandover.online')).toBeTruthy();
    await waitFor(() => expect(document.querySelector('[data-request-id="vreq_1"]')).toBeTruthy());
  });

  it('says in one quiet line that the partner went back and forgot what follows a restore point', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' }), message('r1', TOPIC, {
      author: 'system', source: 'system', type: 'notify', text: 'server words',
      metadata: { event: 'context_returned', point_at: '2026-12-25T00:30:00Z' },
    })]);
    await screen.findByText('I looked.');
    const line = document.querySelector('[data-context-returned]')!;
    expect(line.textContent).toBe('bots.conversation.returnedDivider');
    expect(line.getAttribute('role')).toBe('separator');
    // It goes when a later return makes it untrue.
    mocks.api.listSessionMessages.mockClear();
    act(() => mocks.events!.onMessageUpdated({ id: 'r1', session_id: TOPIC, removed: true } as never));
    expect(document.querySelector('[data-context-returned]')).toBeNull();
    // A read that began before may still bring it: one that begins now lands after it.
    expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(1);
    expect(screen.getByText('I looked.')).toBeTruthy();
  });

  it('follows the Turn, the queue and the model of the partner, told under the id of its Session', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(offersStop()).toBe(false);
    mocks.api.getTurnState.mockResolvedValue(state('running'));
    act(() => mocks.events!.onTurnStart({ session_id: 'ses_other' }));
    expect(offersStop()).toBe(false);
    act(() => mocks.events!.onTurnStart({ session_id: 'ses_cso' }));
    await act(async () => {});
    expect(offersStop()).toBe(true);
    mocks.api.listSessionQueue.mockClear();
    act(() => mocks.events!.onQueueUpdated({ session_id: 'ses_cso' }));
    expect(mocks.api.listSessionQueue).toHaveBeenCalledWith(TOPIC, { cache: false });
    mocks.api.getSession.mockClear();
    act(() => mocks.events!.onSessionActivity({ session_id: 'ses_cso', event: 'updated', title: 'Not this room' } as never));
    await waitFor(() => expect(mocks.api.getSession).toHaveBeenCalled());
    expect(screen.queryByText('Not this room')).toBeNull();
    mocks.api.getTurnState.mockResolvedValue(state('idle'));
    act(() => mocks.events!.onTurnEnd({ session_id: 'ses_cso' } as never));
    await act(async () => {});
    expect(offersStop()).toBe(false);
  });

  it('offers people, partners and chats to mention', async () => {
    mocks.topicSearch.mockResolvedValue([
      {
        id: 'top2222222222',
        title: 'Other partner topic',
        pinned: true,
        sorted_at: '2026-12-27T02:00:00Z',
        partner: 'cso',
        agent_backend: null,
      },
      {
        id: 'top3333333333',
        title: '',
        pinned: false,
        sorted_at: '2026-12-27T01:00:00Z',
        partner: 'main',
        agent_backend: null,
      },
      {
        id: 'sesabc1234567',
        title: 'Ordinary chat',
        pinned: false,
        sorted_at: '2026-12-27T00:00:00Z',
        partner: null,
        agent_backend: 'claude',
      },
    ]);
    const mounted = mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(mocks.composer!.onSearchAgents).toBeTypeOf('function');
    expect(mocks.composer!.onSearchSessions).toBeTypeOf('function');

    // Rebuilding TopicListContext on unrelated list changes leaves onSearchSessions identical.
    const firstSearch = mocks.composer!.onSearchSessions;
    mounted.publishTopicList({ ...NO_TOPIC_LIST, projectsLoaded: true });
    expect(mocks.composer!.onSearchSessions).toBe(firstSearch);

    const listed = await mocks.composer!.onSearchSessions!('');
    expect(mocks.topicSearch).toHaveBeenCalledWith({ q: '', limit: 12, exclude: TOPIC });
    expect(mocks.api.listSessions).not.toHaveBeenCalled();
    expect(listed).toEqual([
      { session_id: 'top2222222222', title: 'Other partner topic', partner: 'cso', agent_backend: null },
      { session_id: 'top3333333333', title: '', partner: 'main', agent_backend: null },
      { session_id: 'sesabc1234567', title: 'Ordinary chat', partner: null, agent_backend: 'claude' },
    ]);

    // Single-character title query still searches the whole topic list server-side.
    await mocks.composer!.onSearchSessions!('报');
    expect(mocks.topicSearch).toHaveBeenLastCalledWith({ q: '报', limit: 12, exclude: TOPIC });
  });

  it('keeps the answer buttons', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'Shall I?', content: { quick_replies: ['Yes', 'No'] } })]);
    expect(await screen.findByRole('button', { name: 'Yes' })).toBeTruthy();
  });

  it('leaves an ordinary chat as it is', async () => {
    mount({ id: 'sesplain00000', visibility: 'foreground', agent_name: 'vibey', agent_backend: 'vibey' }, [
      message('m1', 'sesplain00000', { text: 'Done.' }),
    ], 'running');
    await screen.findByText('Done.');
    openMenu();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'chat.stopNow' })); });
    expect(mocks.api.cancelSession).toHaveBeenCalledExactlyOnceWith('sesplain00000');
    expect(screen.getByTestId('route-picker')).toBeTruthy();
  });

  it('offers Bring back first in an ended topic menu and restores without sending a message', async () => {
    const activeTopic = { ...topic, title: 'Audit', status: 'active' as const, restorable: true };
    mocks.api.restoreSession.mockResolvedValue({ session: activeTopic });
    mount({ ...topic, status: 'archived', restorable: true }, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(screen.getByText('archived.title')).toBeTruthy();

    openMenu();
    const entries = [...screen.getByText('chat.find.menuAction').closest('[role="group"]')!.querySelectorAll('button')];
    expect(entries[0].textContent).toContain('chat.archived.restore');
    expect(screen.queryByText('topics.menu.end')).toBeNull();

    await act(async () => { fireEvent.click(entries[0]); });
    expect(mocks.api.restoreSession).toHaveBeenCalledExactlyOnceWith(TOPIC);
    expect(mocks.apiFetch).not.toHaveBeenCalledWith(`/api/sessions/${TOPIC}/messages`, expect.anything());
    await waitFor(() => expect(screen.queryByText('archived.title')).toBeNull());
    openMenu();
    expect(screen.queryByText('chat.archived.restore')).toBeNull();
  });

  it('clears the archived-Project bar on projects.changed when an open topic becomes restorable again', async () => {
    mount(
      { ...topic, status: 'archived', restorable: false, project_id: 'p1', project_archived: true },
      [message('m1', TOPIC, { text: 'I looked.' })],
    );
    await screen.findByText('I looked.');
    expect(screen.getByText('chat.archived.projectArchivedUnnamed')).toBeTruthy();
    expect(mocks.composer).toBeNull();

    mocks.api.getSession.mockResolvedValue({
      ...topic,
      title: 'Audit',
      status: 'archived',
      restorable: true,
      project_id: 'p1',
    });
    act(() => mocks.events!.onProjectsChanged?.());
    await waitFor(() => expect(screen.queryByText('chat.archived.projectArchivedUnnamed')).toBeNull());
    expect(mocks.composer).not.toBeNull();
    openMenu();
    expect(screen.getByText('chat.archived.restore')).toBeTruthy();
  });

  /** A new topic `id`, opened as `entries` say, left untouched by a tap on the partner; then Back `times` times. */
  const leaveAndGoBack = async (id: string, { deleted = true, entries = 1, first = '/list', times = 1 } = {}) => {
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session: { ...topic, id, title: '', status: 'active', metadata: { opened_empty_by: 'local', opened_empty_token: 'tok' } },
      capabilities: { can_chat: true }, agents: [], default_agent_name: null, config: { ui: {} }, messages: [],
      next_after_id: null, next_before_id: null, turn_state: state('idle'), queued: [], draft: { text: '', updated_at: null },
    });
    mocks.api.discardEmptySession.mockImplementation(async () => {
      if (deleted) mocks.api.getSessionBootstrap.mockRejectedValue(Object.assign(new Error('not_found'), { status: 404 }));
      return { ok: true, deleted };
    });
    window.history.replaceState({ idx: 0, key: 'start' }, '', first);
    render(
      <BrowserRouter>
        <Link to={`/chat/${id}`} state={{}}>new</Link>
        <Link to="/partner">partner</Link>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
          <Route path="*" element={<Address />} />
        </Routes>
      </BrowserRouter>,
    );
    for (let n = 0; n < entries; n += 1) {
      const before = window.history.state.idx;
      // A link to the page he is on replaces its entry; + does not.
      if (n > 0) act(() => { window.history.pushState({ idx: before + 1, key: `again${n}` }, '', `/chat/${id}`); });
      else fireEvent.click(screen.getByText('new'));
    }
    await waitFor(() => expect(mocks.composer).not.toBeNull());
    fireEvent.click(screen.getByText('partner'));
    await waitFor(() => expect(mocks.api.discardEmptySession).toHaveBeenCalledWith(id, { keepalive: true, token: 'tok' }));
    for (let n = 0; n < times; n += 1) {
      act(() => window.history.back());
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 60)); });
    }
  };

  it('goes on to the page before it when Back comes to an untouched topic that is deleted', async () => {
    await leaveAndGoBack('top_gone');
    await waitFor(() => expect(window.location.pathname).toBe('/list'));
  });

  it('leaves the way forward open past a deleted topic', async () => {
    await leaveAndGoBack('top_forward');
    await waitFor(() => expect(window.location.pathname).toBe('/list'));
    act(() => window.history.forward());
    expect(await screen.findByText('chat.notFound')).toBeTruthy();
    expect(window.location.pathname).toBe('/chat/top_forward');
    act(() => window.history.forward());
    await waitFor(() => expect(window.location.pathname).toBe('/partner'));
  });

  it('goes past the same deleted topic standing twice in the history', async () => {
    await leaveAndGoBack('top_twice', { entries: 2 });
    await waitFor(() => expect(window.location.pathname).toBe('/list'));
  });

  it('lets the Inbox take the place of a deleted topic with nothing before it', async () => {
    await leaveAndGoBack('top_first', { entries: 0, first: '/chat/top_first' });
    await waitFor(() => expect(window.location.pathname).toBe('/inbox'));
    expect(window.history.state.idx).toBe(0);
  });

  it('stays in an untouched topic the server kept', async () => {
    await leaveAndGoBack('top_kept', { deleted: false });
    expect(window.location.pathname).toBe('/chat/top_kept');
  });

  it('says in words that a chat is gone, never the code of the answer', async () => {
    mocks.api.getSessionBootstrap.mockRejectedValue(Object.assign(new Error('not_found'), { status: 404, code: 'not_found' }));
    render(
      <MemoryRouter initialEntries={['/chat/top_never']}>
        <Routes><Route path="/chat/:sessionId" element={<ChatPage />} /></Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText('chat.notFound')).toBeTruthy();
    expect(screen.queryByText('not_found')).toBeNull();
  });

  it('re-reads the topic row when bots.changed arrives while initial bootstrap is still in flight', async () => {
    let resolveBootstrap!: (value: unknown) => void;
    mocks.api.getSessionBootstrap.mockReturnValue(new Promise((resolve) => { resolveBootstrap = resolve; }));
    mocks.api.getSession.mockResolvedValue({ ...topic, title: 'Audit', status: 'active', model: 'new-model' });
    render(
      <MemoryRouter initialEntries={[`/chat/${TOPIC}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => expect(mocks.events).not.toBeNull());
    act(() => mocks.events!.onBotsChanged({ handle: 'cso' }));
    expect(mocks.api.getSession).not.toHaveBeenCalled();

    await act(async () => {
      resolveBootstrap({
        session: { ...topic, title: 'Audit', status: 'active', model: 'old-model', metadata: {} },
        capabilities: { can_chat: true },
        agents: [{ id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' }],
        default_agent_name: 'vibey',
        config: { ui: {} },
        messages: [message('m1', TOPIC, { text: 'I looked.' })],
        next_after_id: null,
        next_before_id: null,
        turn_state: state('idle'),
        queued: [],
        draft: { text: '', updated_at: null },
      });
    });
    await waitFor(() => expect(mocks.api.getSession).toHaveBeenCalledWith(TOPIC, expect.objectContaining({ cache: false })));
  });

  it('does not blame an archived Project on a non-restorable topic unless project_archived is true', async () => {
    mount({ ...topic, status: 'archived', restorable: false, project_id: 'p1' }, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(screen.queryByText('chat.archived.projectArchived')).toBeNull();
    expect(screen.queryByText('chat.archived.projectArchivedUnnamed')).toBeNull();
    cleanup();

    mount(
      { ...topic, status: 'archived', restorable: false, project_id: 'p1', project_archived: true },
      [message('m1', TOPIC, { text: 'I looked.' })],
    );
    await screen.findByText('I looked.');
    expect(screen.getByText('chat.archived.projectArchivedUnnamed')).toBeTruthy();
  });

  it('refreshes and reconciles an open topic on bots.changed for its partner, ignoring other partners', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    mocks.api.getSession.mockClear();
    mocks.api.listSessionMessages.mockClear();

    act(() => mocks.events!.onBotsChanged({ handle: 'other' }));
    act(() => mocks.events!.onBotsChanged({ handle: 'cso', order_only: true }));
    expect(mocks.api.getSession).not.toHaveBeenCalled();
    expect(mocks.api.listSessionMessages).not.toHaveBeenCalled();

    act(() => mocks.events!.onBotsChanged({ handle: 'cso' }));
    await waitFor(() => expect(mocks.api.getSession).toHaveBeenCalledWith(TOPIC, expect.objectContaining({ cache: false })));
    await waitFor(() => expect(mocks.api.listSessionMessages).toHaveBeenCalled());
  });

  it('shows the partner face immediately when opened from an Inbox row before bootstrap answers', async () => {
    mocks.inbox.inboxSessions = [{
      session_id: TOPIC,
      scope_id: null,
      project_id: null,
      project_name: null,
      title: 'Audit',
      partner: 'cso',
      agent_backend: 'vibey',
      last_activity_at: '2026-12-25T01:00:00Z',
      unread: true,
      unread_count: 1,
    } as InboxSession];
    mocks.api.getSessionBootstrap.mockReturnValue(new Promise(() => {}));
    render(
      <MemoryRouter initialEntries={[`/chat/${TOPIC}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const face = await screen.findByRole('link', { name: 'Security', description: 'bots.openConversation' });
    expect(face.getAttribute('href')).toBe('/chat/ses_cso');
  });

  it('shows a single read-only line in place of the composer on an active topic whose partner is gone, while keeping rename and end', async () => {
    mocks.bot = null;
    mocks.botsListed = true;
    const entry = { icon: () => null, onSelect: vi.fn() };
    mocks.sessionActions = [{ ...entry, id: 'end', group: 'end', label: 'topics.menu.end' }];
    const { container } = mount(
      { ...topic, person_id: null },
      [message('m1', TOPIC, { text: 'I looked.', content: { quick_replies: ['Yes'] } })],
      'running',
    );
    await screen.findByText('I looked.');

    const bar = container.querySelector('[data-archived-chat-bar]');
    expect(bar).toBeTruthy();
    expect(bar!.textContent).toBe('topics.partnerGone');
    expect(screen.queryByRole('button', { name: 'chat.archived.restore' })).toBeNull();
    expect(mocks.composer).toBeNull();
    expect(mocks.dropDisabled).toBe(true);
    expect(mocks.insertTarget).toBeNull();
    expect(screen.queryByText('ask in a new topic')).toBeNull();
    expect(screen.queryByTestId('route-picker')).toBeNull();
    expect((screen.getByRole('button', { name: 'Yes' }) as HTMLButtonElement).disabled).toBe(true);

    openMenu();
    mocks.sessionActions = [];
    expect(screen.getByText('topics.menu.end')).toBeTruthy();
    expect(screen.queryByText('bots.conversation.editProfile')).toBeNull();
    expect(screen.queryByText('bots.conversation.reset')).toBeNull();
    expect(screen.queryByText('chat.stopNow')).toBeNull();
  });

  it('treats server person_id: null as partner gone even when bots are unlisted or another partner reused the handle', async () => {
    mocks.botsListed = false;
    mocks.bot = null;
    const unlisted = mount({ ...topic, person_id: null }, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(unlisted.container.querySelector('[data-archived-chat-bar]')?.textContent).toBe('topics.partnerGone');
    expect(mocks.composer).toBeNull();
    cleanup();

    // A brand-new partner took the old handle; the topic's own partner_agent_id is still gone.
    mocks.botsListed = true;
    mocks.bot = cso;
    const reused = mount({ ...topic, person_id: null }, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(reused.container.querySelector('[data-archived-chat-bar]')?.textContent).toBe('topics.partnerGone');
    expect(mocks.composer).toBeNull();
    expect(screen.queryByRole('link', { name: 'Security' })).toBeNull();
    expect(screen.getByRole('img', { name: 'cso' })).toBeTruthy();
    openMenu();
    expect(screen.queryByText('bots.conversation.editProfile')).toBeNull();
    expect(screen.queryByText('bots.conversation.reset')).toBeNull();
  });

  it('does not flash partner gone while the partner roster is still loading for a live partner', async () => {
    mocks.bot = null;
    mocks.botsListed = false;
    const { container } = mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(container.querySelector('[data-archived-chat-bar]')).toBeNull();
    expect(mocks.composer).not.toBeNull();
  });

  it.each([
    ['active Project', { ...topic, status: 'archived' as const, restorable: true, person_id: null }],
    ['archived Project', { ...topic, status: 'archived' as const, restorable: false, project_id: 'p1', project_archived: true, person_id: null }],
  ])('shows the same partner-gone line with no restore or reopen hint on an ended topic (%s)', async (_label, endedSession) => {
    mocks.bot = null;
    mocks.botsListed = true;
    const { container } = mount(endedSession, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');

    const bar = container.querySelector('[data-archived-chat-bar]');
    expect(bar).toBeTruthy();
    expect(bar!.textContent).toBe('topics.partnerGone');
    expect(screen.queryByRole('button', { name: 'chat.archived.restore' })).toBeNull();
    expect(screen.queryByText('chat.archived.projectArchivedUnnamed')).toBeNull();
    expect(screen.queryByText('chat.archived.projectArchived')).toBeNull();
    expect(mocks.composer).toBeNull();
    expect(screen.queryByTestId('show-page-launch')).toBeNull();

    openMenu();
    expect(screen.queryByText('chat.archived.restore')).toBeNull();
  });

  it('hides Show Page on an active gone-partner topic when no page exists, and opens an existing page directly without ensure or annotate', async () => {
    mocks.bot = null;
    mocks.botsListed = true;
    mocks.api.probeShowPageAccess.mockResolvedValue({ status: 'denied', access: null });
    mount({ ...topic, person_id: null }, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(screen.queryByTestId('show-page-launch')).toBeNull();
    cleanup();

    mocks.api.ensureShowPage.mockClear();
    mocks.api.probeShowPageAccess.mockResolvedValue({
      status: 'granted',
      access: {
        ok: true,
        mode: 'personal',
        ownership_status: 'created',
        instance_id: null,
        organization_id: null,
        policy_organization_id: null,
        access_level: 'owner',
        group_ids: [],
        policy_revision: null,
        last_applied_control_plane_revision: null,
        can_use: true,
        can_manage: true,
        can_publish_public: true,
      },
    });
    mount({ ...topic, person_id: null }, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    const launch = await screen.findByTestId('show-page-launch');
    await act(async () => { fireEvent.click(launch); });
    await waitFor(() => expect(screen.getByTestId('show-page-launch').getAttribute('data-open')).toBe('true'));
    expect(mocks.api.ensureShowPage).not.toHaveBeenCalled();
    expect(screen.queryByTestId('show-page-annotate')).toBeNull();
    expect(screen.getByTestId('show-page-share')).toBeTruthy();
  });

  it('keeps an existing Show Page openable (without ensure or annotate) on an ended gone-partner topic unless its Project is archived', async () => {
    window.localStorage.clear();
    mocks.bot = null;
    mocks.botsListed = true;
    mocks.api.ensureShowPage.mockClear();
    const granted = {
      status: 'granted' as const,
      access: {
        ok: true as const,
        mode: 'personal' as const,
        ownership_status: 'created' as const,
        instance_id: null,
        organization_id: null,
        policy_organization_id: null,
        access_level: 'owner' as const,
        group_ids: [],
        policy_revision: null,
        last_applied_control_plane_revision: null,
        can_use: true,
        can_manage: true,
        can_publish_public: true,
      },
    };
    mocks.api.probeShowPageAccess.mockResolvedValue(granted);
    const activeProjectEnded = mount(
      { ...topic, status: 'archived', restorable: true, person_id: null },
      [message('m1', TOPIC, { text: 'I looked.' })],
    );
    await screen.findByText('I looked.');
    expect(activeProjectEnded.container.querySelector('[data-archived-chat-bar]')?.textContent).toBe('topics.partnerGone');
    const launch = await screen.findByTestId('show-page-launch');
    expect(launch.getAttribute('data-open')).toBe('false');
    await act(async () => { fireEvent.click(launch); });
    await waitFor(() => expect(screen.getByTestId('show-page-launch').getAttribute('data-open')).toBe('true'));
    expect(mocks.api.ensureShowPage).not.toHaveBeenCalled();
    expect(screen.queryByTestId('show-page-annotate')).toBeNull();
    cleanup();

    // Reopening the ended topic remembers its Show Page view rather than falling back to Chat.
    mocks.api.probeShowPageAccess.mockResolvedValue(granted);
    mount(
      { ...topic, status: 'archived', restorable: true, person_id: null },
      [message('m1', TOPIC, { text: 'I looked.' })],
    );
    await waitFor(() => expect(screen.getByTestId('show-page-launch').getAttribute('data-open')).toBe('true'));
    expect(mocks.api.ensureShowPage).not.toHaveBeenCalled();
    expect(screen.queryByTestId('show-page-annotate')).toBeNull();
    cleanup();

    // Archived Project shuts the topic's Show Page even if an access probe resolves granted.
    window.localStorage.clear();
    mocks.api.probeShowPageAccess.mockResolvedValue(granted);
    mount(
      { ...topic, status: 'archived', restorable: false, project_id: 'p1', project_archived: true, person_id: null },
      [message('m1', TOPIC, { text: 'I looked.' })],
    );
    await screen.findByText('I looked.');
    await act(async () => {});
    expect(screen.queryByTestId('show-page-launch')).toBeNull();
  });
});
