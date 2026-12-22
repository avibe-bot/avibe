/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type {
  SessionRuntimeState,
  VibeAgentBrief,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import { createSessionsApi } from '../../lib/apiClient/domains/sessionsApi';
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import {
  REVISION_SHOWN_DWELL_MS,
  SEEN_REVISIONS_COALESCE_MS,
  type ShownRevisionEntry,
} from '../../lib/messageRevision';
import { forgetSessionUnacknowledgedSends } from '../../lib/unacknowledgedSends';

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
    markSessionRead: vi.fn(),
    waitForAgentActivityConfigMutations: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    recoverSessionDraftAfterRejectedSend: vi.fn(),
    reconcileSessionDraftAfterSend: vi.fn(),
    convergeSessionArchived: vi.fn(),
    cacheSessionDraft: vi.fn(),
    setSessionDraft: vi.fn(),
  },
  apiFetch: vi.fn(),
  reviseLatest: true,
  pagePresented: true,
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  readerPrincipal: 'local' as string | null,
  events: null as null | {
    onConnected?: () => void;
    onMessageNew?: (message: WorkbenchMessage) => void;
    onMessageUpdated?: (message: WorkbenchMessage) => void;
    onQueueUpdated?: (data: { session_id: string }) => void;
  },
  composer: null as ComposerProps | null,
  restoreUnsent: vi.fn((_unsent: unknown) => true),
  canRestoreUnsent: vi.fn(() => true),
  withdrawUnsent: vi.fn((_unsent: unknown) => true),
  inbox: {
    unreadBySession: {} as Record<string, number>,
    markRead: vi.fn(),
  },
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
  useInstanceAuthorization: () => ({
    capabilities: mocks.capabilities,
    readerPrincipal: mocks.readerPrincipal,
    reviseLatest: mocks.reviseLatest,
    sessionWhiteboard: false,
  }),
}));

vi.mock('../../lib/pageActivity', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../lib/pageActivity')>();
  return {
    ...actual,
    usePageActive: () => mocks.pagePresented,
    usePagePresented: () => mocks.pagePresented,
  };
});

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: vi.fn(),
}));

vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => false,
  useIsDesktop: () => false,
}));

vi.mock('../../lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../../lib/useFileDrop', () => ({
  useFileDrop: () => ({ dragging: false, handlers: {} }),
}));

vi.mock('../../lib/usePendingVaultRequests', () => ({
  usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn() }),
}));

vi.mock('./useSessionActions', () => ({
  useSessionActions: () => ({
    actions: [],
    archiveDialog: null,
    requestArchive: () => {},
    canArchive: false,
  }),
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: () => null,
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: () => null,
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

vi.mock('./Composer', async () => {
  const { useImperativeHandle } = await import('react');
  return {
    Composer: (props: ComposerProps & { ref?: React.Ref<unknown> }) => {
      mocks.composer = props;
      useImperativeHandle(props.ref, () => ({
        restoreUnsent: (unsent: unknown) => mocks.restoreUnsent(unsent),
        canRestoreUnsent: () => mocks.canRestoreUnsent(),
        withdrawUnsent: (unsent: unknown) => mocks.withdrawUnsent(unsent),
      }));
      return <div data-testid="composer" />;
    },
  };
});

import { ChatPage } from './ChatPage';

const BOT_SESSION = 'ses_pm';

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const runningTurnState: SessionRuntimeState = {
  ...idleTurnState,
  in_flight: true,
  foreground: 'running',
};

const defaultAgents: VibeAgentBrief[] = [
  { name: 'codex', backend: 'codex', enabled: true } as VibeAgentBrief,
];

function makeSession(): WorkbenchSession {
  return {
    id: BOT_SESSION,
    scope_id: 'scope_bot_pm',
    project_id: null,
    title: 'PM',
    agent_id: 'agt-codex',
    agent_name: 'codex',
    agent_backend: 'codex',
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    agent_status: 'idle',
    pinned: false,
    workdir: '/work',
    native_session_id: null,
    created_at: '2026-12-22T07:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    last_active_at: '2026-12-22T07:00:00Z',
    metadata: { kind: 'bot' },
  };
}

function makeMsg(id: string, over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id,
    scope_id: 'scope_bot_pm',
    session_id: BOT_SESSION,
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: 'pm',
    native_message_id: null,
    parent_native_message_id: null,
    text: `Body ${id}`,
    content: {},
    metadata: {},
    created_at: '2026-12-22T07:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    delivered_at: '2026-12-22T07:00:00Z',
    read_at: '2026-12-22T07:01:00Z',
    ...over,
  };
}

function makeBootstrap(
  messages: WorkbenchMessage[],
  over: {
    turn_state?: SessionRuntimeState;
    unread_count?: number;
    first_unread_message_id?: string | null;
    next_before_id?: string | null;
    queued?: WorkbenchMessage[];
  } = {},
) {
  return {
    session: makeSession(),
    capabilities: { can_chat: true },
    agents: defaultAgents,
    default_agent_name: 'codex',
    config: { ui: { show_agent_activity: false } },
    messages,
    queued: over.queued ?? [],
    next_after_id: null,
    next_before_id: over.next_before_id ?? null,
    draft: { text: '', updated_at: null },
    turn_state: over.turn_state ?? idleTurnState,
    unread_count: over.unread_count ?? 0,
    first_unread_message_id: over.first_unread_message_id ?? null,
  };
}

function postedMessagesBodies(): Record<string, unknown>[] {
  return mocks.apiFetch.mock.calls
    .filter(([url, init]) => {
      const method = (init as { method?: string } | undefined)?.method;
      return method === 'POST' && String(url).includes('/messages');
    })
    .map(([, init]) => JSON.parse((init as { body: string }).body) as Record<string, unknown>);
}

function postedMessagesBody(callIndex = 0): Record<string, unknown> {
  const bodies = postedMessagesBodies();
  expect(bodies[callIndex]).toBeTruthy();
  return bodies[callIndex];
}

function installObserverHarness() {
  const observed: Array<{
    target: Element;
    callback: IntersectionObserverCallback;
    disconnected: boolean;
  }> = [];
  class MockIntersectionObserver implements IntersectionObserver {
    readonly root = null;
    readonly rootMargin = '';
    readonly thresholds = [0];
    private readonly cb: IntersectionObserverCallback;
    private entry: { target: Element; callback: IntersectionObserverCallback; disconnected: boolean } | null =
      null;

    constructor(cb: IntersectionObserverCallback) {
      this.cb = cb;
    }

    observe(target: Element) {
      this.entry = { target, callback: this.cb, disconnected: false };
      observed.push(this.entry);
    }
    unobserve() {}
    disconnect() {
      if (this.entry) this.entry.disconnected = true;
    }
    takeRecords(): IntersectionObserverEntry[] {
      return [];
    }
  }
  vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);
  return observed;
}

function mountChat(route = `/chat/${BOT_SESSION}`) {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <Routes>
        <Route path="/chat/:sessionId" element={<ChatPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('ChatPage revise-latest sends (held_revision + seen_revisions)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.reviseLatest = true;
    mocks.pagePresented = true;
    mocks.readerPrincipal = 'local';
    mocks.events = null;
    mocks.composer = null;
    mocks.inbox.unreadBySession = {};
    mocks.inbox.markRead.mockResolvedValue(true);
    setLocalSnapshotPrincipal('local');
    forgetSessionUnacknowledgedSends(BOT_SESSION);

    mocks.api.connectWorkbenchEvents.mockImplementation((h: typeof mocks.events) => {
      mocks.events = h;
      return () => undefined;
    });
    mocks.api.onSessionArchived.mockReturnValue(() => undefined);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({});
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [],
      next_before_id: null,
      next_after_id: null,
    });
    mocks.api.markSessionRead.mockResolvedValue({
      updated: 0,
      unread_counts: {},
      unread_by_session: {},
    });
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
    mocks.api.probeShowPageAccess.mockResolvedValue({ ok: false });
    mocks.api.getCachedSessionDraft.mockReturnValue(null);
    mocks.api.reconcileSessionDraftAfterSend.mockResolvedValue(undefined);
    mocks.api.recoverSessionDraftAfterRejectedSend.mockResolvedValue(undefined);
    mocks.apiFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (init?.method === 'POST' && String(url).includes('/messages')) {
        const parsed = init.body ? JSON.parse(init.body) : {};
        return new Response(
          JSON.stringify(
            makeMsg('m_user_sent', {
              author: 'user',
              type: 'user',
              source: 'user',
              text: parsed.text ?? '',
              metadata: parsed.metadata ?? {},
            }),
          ),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    forgetSessionUnacknowledgedSends(BOT_SESSION);
    setLocalSnapshotPrincipal(null);
  });

  it('sends held_revision on typed composer submit (including withdrawn newest Bot row) and omits on voice, unrevised newest, historical window, and switch off (asserting exact body)', async () => {
    const revBot = makeMsg('m1', {
      text: 'Latest Bot reply',
      revision: 2,
      revised_at: '2026-12-22T07:42:00Z',
      seen_revision: 2,
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([revBot]));
    const view1 = mountChat();
    await screen.findByText('Latest Bot reply');

    // 1. Typed composer send -> includes metadata.held_revision.
    await act(async () => {
      await mocks.composer!.onSend('Sounds good', [], [], undefined);
    });
    const typedBody = postedMessagesBody(0);
    expect((typedBody.metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm1',
      revision: 2,
    });

    // 2. Voice send -> omits held_revision.
    mocks.apiFetch.mockClear();
    await act(async () => {
      await mocks.composer!.onSend('Spoken reply', [], [], { input: 'voice' });
    });
    const voiceBody = postedMessagesBody(0);
    expect((voiceBody.metadata as Record<string, unknown>).input).toBe('voice');
    expect('held_revision' in (voiceBody.metadata as Record<string, unknown>)).toBe(false);

    // 3. Newest Bot message withdrawn -> still sends its revision like any other.
    mocks.apiFetch.mockClear();
    act(() => {
      mocks.events?.onMessageUpdated?.(
        makeMsg('m1', {
          text: '',
          revision: 3,
          revised_at: '2026-12-22T07:48:00Z',
          withdrawn: true,
        }),
      );
    });
    await act(async () => {
      await mocks.composer!.onSend('After withdraw', [], [], undefined);
    });
    expect((postedMessagesBody(0).metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm1',
      revision: 3,
    });

    // 4. Newer Bot message without revision -> omits held_revision (never falls back to older revised row).
    mocks.apiFetch.mockClear();
    act(() => {
      mocks.events?.onMessageNew?.(
        makeMsg('m2', {
          text: 'Unrevised Bot reply',
          created_at: '2026-12-22T08:00:00Z',
          delivered_at: '2026-12-22T08:00:00Z',
          revision: undefined,
        }),
      );
    });
    await screen.findByText('Unrevised Bot reply');
    await act(async () => {
      await mocks.composer!.onSend('After unrevised', [], [], undefined);
    });
    expect('held_revision' in (postedMessagesBody(0).metadata as Record<string, unknown>)).toBe(
      false,
    );
    view1.unmount();

    // 5. Historical window (deep link around older message with next_after_id non-null) -> omits held_revision.
    mocks.apiFetch.mockClear();
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([revBot]));
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [makeMsg('m_old', { text: 'Old revised row', revision: 2, revised_at: '2026-12-22T07:10:00Z', seen_revision: 2 })],
      next_before_id: null,
      next_after_id: 'm1',
    });
    const view2 = mountChat(`/chat/${BOT_SESSION}?msg=m_old`);
    await screen.findByText('Old revised row');
    await act(async () => {
      await mocks.composer!.onSend('From historical window', [], [], undefined);
    });
    expect('held_revision' in (postedMessagesBody(0).metadata as Record<string, unknown>)).toBe(
      false,
    );
    view2.unmount();

    // 6. Switch OFF -> sends EXACTLY today's body (assert whole body).
    mocks.reviseLatest = false;
    mocks.apiFetch.mockClear();
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([revBot]));
    const view3 = mountChat();
    await screen.findByText('Latest Bot reply');
    await act(async () => {
      await mocks.composer!.onSend('Switch off send', [], [], undefined);
    });
    const switchOffBody = postedMessagesBody(0);
    expect(switchOffBody).toEqual({
      text: 'Switch off send',
      metadata: {
        client_message_id: expect.any(String),
      },
    });
    view3.unmount();
  });

  it('captures the revision held at click time for queued sends even if a newer revision arrives while queued', async () => {
    const rev1 = makeMsg('m1', { text: 'v1 text', revision: 1, revised_at: null });
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([rev1], { turn_state: runningTurnState }),
    );
    let resolvePost!: (res: Response) => void;
    mocks.apiFetch.mockImplementation(async (url: string, init?: { method?: string }) => {
      if (init?.method === 'POST' && String(url).includes('/messages')) {
        return new Promise<Response>((resolve) => {
          resolvePost = resolve;
        });
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    mountChat();
    await screen.findByText('v1 text');

    let sendPromise!: Promise<unknown>;
    act(() => {
      sendPromise = Promise.resolve(mocks.composer!.onSend('Queued reply', [], [], undefined));
    });
    // Rewrite arrives while the queued POST is in flight.
    act(() => {
      mocks.events?.onMessageUpdated?.(
        makeMsg('m1', {
          text: 'v2 text',
          revision: 2,
          revised_at: '2026-12-22T07:45:00Z',
        }),
      );
    });
    await act(async () => {
      resolvePost(
        new Response(JSON.stringify({ id: 'q_1', queued: true, state: 'queued' }), {
          status: 202,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      await sendPromise;
    });

    expect((postedMessagesBody(0).metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm1',
      revision: 1,
    });
  });

  it('sends the tapped row id and drawn revision on quick-reply click, even when a newer message exists or an older row is tapped', async () => {
    const olderQuestion = makeMsg('m_old_q', {
      text: 'Older question',
      created_at: '2026-12-22T07:00:00Z',
      delivered_at: '2026-12-22T07:00:00Z',
      revision: 1,
      revised_at: null,
      content: { quick_replies: ['Pick old'] },
    });
    const newerReply = makeMsg('m_new_r', {
      text: 'Newer Bot reply',
      created_at: '2026-12-22T07:05:00Z',
      delivered_at: '2026-12-22T07:05:00Z',
      revision: 3,
      revised_at: '2026-12-22T07:42:00Z',
      seen_revision: 3,
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([olderQuestion, newerReply]));

    mountChat();
    const btn = await screen.findByRole('button', { name: 'Pick old' });
    await act(async () => {
      fireEvent.click(btn);
    });

    const body = postedMessagesBody(0);
    expect(body.text).toBe('Pick old');
    expect((body.metadata as Record<string, unknown>).quick_reply_for).toBe('m_old_q');
    expect((body.metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm_old_q',
      revision: 1,
    });
  });

  it('resends an unacknowledged send kept across reload with the revision held at the first click (or none), never a newer revision', async () => {
    // Seed an unacknowledged send from an earlier click that held m1@1.
    localStorage.setItem(
      `avibe.unacknowledged-send.v1.${BOT_SESSION}:cli_before_reload`,
      JSON.stringify({
        version: 1,
        sessionId: BOT_SESSION,
        clientId: 'cli_before_reload',
        principal: 'local',
        text: 'Restored text',
        attachments: [],
        sentAt: Date.now() - 10_000,
        heldRevision: { message_id: 'm1', revision: 1 },
      }),
    );

    // After reload, m1 is now at revision 3.
    const rev3 = makeMsg('m1', {
      text: 'Rewritten v3 after reload',
      revision: 3,
      revised_at: '2026-12-22T07:50:00Z',
      seen_revision: 3,
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([rev3]));
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [rev3],
      next_before_id: null,
      next_after_id: null,
    });

    mountChat();
    await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1));

    // User clicks Send on the restored draft -> carries m1@1, NOT m1@3!
    await act(async () => {
      await mocks.composer!.onSend('Restored text', [], [], undefined);
    });
    expect((postedMessagesBody(0).metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm1',
      revision: 1,
    });

    // Next fresh typed send in the same visit carries current m1@3.
    mocks.apiFetch.mockClear();
    await act(async () => {
      await mocks.composer!.onSend('Fresh follow-up', [], [], undefined);
    });
    expect((postedMessagesBody(0).metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm1',
      revision: 3,
    });
    cleanup();

    // Case B: restored unacknowledged send whose first click held NO revision omits held_revision (never uses rev 3).
    mocks.restoreUnsent.mockClear();
    mocks.apiFetch.mockClear();
    localStorage.setItem(
      `avibe.unacknowledged-send.v1.${BOT_SESSION}:cli_no_rev`,
      JSON.stringify({
        version: 1,
        sessionId: BOT_SESSION,
        clientId: 'cli_no_rev',
        principal: 'local',
        text: 'Restored without held',
        attachments: [],
        sentAt: Date.now() - 10_000,
      }),
    );
    mountChat();
    await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1));
    await act(async () => {
      await mocks.composer!.onSend('Restored without held', [], [], undefined);
    });
    expect('held_revision' in (postedMessagesBody(0).metadata as Record<string, unknown>)).toBe(
      false,
    );
  });

  it('coalesces a burst of shown revisions into one safe-bounded mark-read, leaves unseen tail unread, sends nothing while unfocused, and keeps the since-line', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    const observed = installObserverHarness();

    const readRevA = makeMsg('m_a', {
      text: 'Rewritten A',
      created_at: '2026-12-22T07:00:00Z',
      delivered_at: '2026-12-22T07:00:00Z',
      read_at: '2026-12-22T07:01:00Z',
      revision: 2,
      revised_at: '2026-12-22T07:10:00Z',
      seen_revision: null,
    });
    const readRevB = makeMsg('m_b', {
      text: 'Rewritten B',
      created_at: '2026-12-22T07:02:00Z',
      delivered_at: '2026-12-22T07:02:00Z',
      read_at: '2026-12-22T07:03:00Z',
      revision: 3,
      revised_at: '2026-12-22T07:15:00Z',
      seen_revision: 1,
    });
    const unreadTail = makeMsg('m_tail_unread', {
      text: 'Unseen tail reply',
      created_at: '2026-12-22T07:20:00Z',
      delivered_at: '2026-12-22T07:20:00Z',
      read_at: null,
    });

    // 1. Start unfocused -> zero observers attached, zero mark-read calls sent.
    mocks.pagePresented = false;
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([readRevA, readRevB, unreadTail]),
    );
    const view = mountChat();
    await act(async () => {
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
    });
    expect(screen.getByText('Rewritten A')).toBeTruthy();
    expect(observed).toHaveLength(0);
    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // 2. Focus returns -> both since-lines are observed; both intersect for 500 ms within the same burst.
    mocks.pagePresented = true;
    view.rerender(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(observed).toHaveLength(2);
    expect(document.querySelectorAll('[data-since-line]')).toHaveLength(2);

    act(() => {
      for (const entry of observed) {
        entry.callback(
          [{ isIntersecting: true, target: entry.target } as IntersectionObserverEntry],
          {} as IntersectionObserver,
        );
      }
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
    // Coalesce window (1 s) has not elapsed yet -> still 0 calls.
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
      await Promise.resolve();
    });

    // Exactly ONE request for the burst, with safe `until_message_id: 'm_a'` (strictly before `m_tail_unread`!)
    // and NOT calling `inbox.markRead` (unread count untouched).
    expect(mocks.inbox.markRead).not.toHaveBeenCalled();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(mocks.api.markSessionRead).toHaveBeenCalledWith(BOT_SESSION, 'm_a', {
      handleError: false,
      seenRevisions: [
        { message_id: 'm_a', revision: 2 },
        { message_id: 'm_b', revision: 3 },
      ],
    });

    // Both since-lines STAY visible for the rest of this visit after sending.
    expect(document.querySelectorAll('[data-since-line]')).toHaveLength(2);

    // No duplicate send for the same revisions in this visit.
    act(() => {
      vi.advanceTimersByTime(5_000);
    });
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
  });

  it('handles standalone seen_revisions failure silently without retry loops, and attaches pending seen_revisions to the next ordinary mark-read', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    const observed = installObserverHarness();

    const readRev = makeMsg('m_rev', {
      text: 'Rewritten body',
      created_at: '2026-12-22T07:00:00Z',
      delivered_at: '2026-12-22T07:00:00Z',
      read_at: '2026-12-22T07:01:00Z',
      revision: 2,
      revised_at: '2026-12-22T07:10:00Z',
      seen_revision: null,
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([readRev]));
    mocks.api.markSessionRead.mockRejectedValueOnce(new Error('network down'));

    const view = mountChat();
    await act(async () => {
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
    });
    expect(observed).toHaveLength(1);

    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
    await act(async () => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
      await Promise.resolve();
    });

    // Failed standalone call: no alert/error shown, no unread mutation, no automatic retry timer.
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(mocks.inbox.markRead).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);

    // Next natural call: a new unread message arrives, triggering ordinary markInboxRead -> attaches pending seen_revisions!
    mocks.inbox.unreadBySession = { [BOT_SESSION]: 1 };
    await act(async () => {
      view.rerender(
        <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatPage />} />
          </Routes>
        </MemoryRouter>,
      );
      await Promise.resolve();
    });
    expect(mocks.inbox.markRead).toHaveBeenCalledWith(BOT_SESSION, undefined, [
      { message_id: 'm_rev', revision: 2 },
    ]);
  });

  it('keeps markSessionRead body byte-for-byte identical when switch is off / no seen_revisions', async () => {
    const postJson = vi.fn(async () => ({ updated: 1, unread_counts: {}, unread_by_session: {} }));
    const { api: sessionsApi } = createSessionsApi({
      transport: {
        getJson: vi.fn(),
        getCachedJson: vi.fn(),
        postJson,
        patchJson: vi.fn(),
        putJson: vi.fn(),
        deleteJson: vi.fn(),
        requestJson: vi.fn(),
        invalidateReadCache: vi.fn(),
      } as never,
      emitLocalSessionActivity: vi.fn(),
    });

    // Plain markSessionRead (switch off): body is `{}` and opts `{ handleError: false }`.
    await sessionsApi.markSessionRead('ses_1', undefined, { handleError: false });
    expect(postJson).toHaveBeenLastCalledWith(
      '/api/sessions/ses_1/mark-read',
      {},
      { handleError: false },
    );

    // With seen_revisions (switch on): attaches `until_message_id` and `seen_revisions` (capped at 20).
    const twentyFive: ShownRevisionEntry[] = Array.from({ length: 25 }, (_, i) => ({
      message_id: `m_${i + 1}`,
      revision: 2,
    }));
    await sessionsApi.markSessionRead('ses_1', 'm_1', {
      handleError: false,
      seenRevisions: twentyFive,
    });
    const lastCall = postJson.mock.calls[postJson.mock.calls.length - 1];
    expect(lastCall[0]).toBe('/api/sessions/ses_1/mark-read');
    expect(lastCall[1]).toEqual({
      until_message_id: 'm_1',
      seen_revisions: twentyFive.slice(0, 20),
    });
    expect(lastCall[2]).toEqual({ handleError: false });
  });
});
