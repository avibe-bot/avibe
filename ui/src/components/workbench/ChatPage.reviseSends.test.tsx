/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';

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
import { describeInRooms, testRoom } from './rooms.testkit';

let room = testRoom('main', 'ses_pm');
let BOT_SESSION = room.id;

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const defaultAgents: VibeAgentBrief[] = [
  { name: 'codex', backend: 'codex', enabled: true } as VibeAgentBrief,
];

function makeSession(id = BOT_SESSION): WorkbenchSession {
  return {
    id,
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
    metadata: room.kind === 'main' ? { kind: 'bot' } : {},
    ...room.fields,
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

describeInRooms('ChatPage revise-latest sends (held_revision + seen_revisions)', ['main', 'topic'], 'ses_pm', (entered) => {
  room = entered;
  BOT_SESSION = entered.id;
}, (kind) => {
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
    Element.prototype.scrollIntoView = vi.fn();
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

    // 2. Voice send without captured held_revision (nothing captured at press) -> omits held_revision (never falls back to newest).
    mocks.apiFetch.mockClear();
    await act(async () => {
      await mocks.composer!.onSend('Spoken reply without press held', [], [], { input: 'voice' });
    });
    const voiceBody = postedMessagesBody(0);
    expect((voiceBody.metadata as Record<string, unknown>).input).toBe('voice');
    expect('held_revision' in (voiceBody.metadata as Record<string, unknown>)).toBe(false);

    // 2b. Voice send carrying press-captured held_revision -> keeps that version even when a newer revision is loaded.
    mocks.apiFetch.mockClear();
    await act(async () => {
      await mocks.composer!.onSend('Spoken reply with press held', [], [], {
        input: 'voice',
        held_revision: { message_id: 'm1', revision: 1 },
      });
    });
    const voiceHeldBody = postedMessagesBody(0);
    expect((voiceHeldBody.metadata as Record<string, unknown>).input).toBe('voice');
    expect((voiceHeldBody.metadata as Record<string, unknown>).held_revision).toEqual({
      message_id: 'm1',
      revision: 1,
    });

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

  it('sends the tapped row id and drawn revision on quick-reply click (no bound fields) and exact today body when switch is off', async () => {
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

    const view1 = mountChat();
    const btn = await screen.findByRole('button', { name: 'Pick old' });
    await act(async () => {
      fireEvent.click(btn);
    });

    const body = postedMessagesBody(0);
    expect(body).toEqual({
      text: 'Pick old',
      metadata: {
        quick_reply_for: 'm_old_q',
        held_revision: { message_id: 'm_old_q', revision: 1 },
        held_revisions: [{ message_id: 'm_new_r', revision: 3 }],
        client_message_id: expect.any(String),
      },
    });
    // Tap payload must NOT carry top-level `operation_id` or `revision` (the bound-reply form).
    expect('operation_id' in body).toBe(false);
    expect('revision' in body).toBe(false);
    view1.unmount();

    // Switch OFF: whole tap body is byte-for-byte today's body (no held_revision).
    mocks.reviseLatest = false;
    mocks.apiFetch.mockClear();
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([olderQuestion, newerReply]));
    const view2 = mountChat();
    const btnOff = await screen.findByRole('button', { name: 'Pick old' });
    await act(async () => {
      fireEvent.click(btnOff);
    });
    expect(postedMessagesBody(0)).toEqual({
      text: 'Pick old',
      metadata: {
        quick_reply_for: 'm_old_q',
        client_message_id: expect.any(String),
      },
    });
    view2.unmount();
  });

  it('coalesces a burst of shown revisions into one mark_read:false call leaving an unseen unread tail unread, sends nothing while unfocused, and keeps the since-line', async () => {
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

    // Historical window with a real unread reply at the unseen tail (`unreadBySession: 1`, `next_after_id` non-null).
    mocks.inbox.unreadBySession = { [BOT_SESSION]: 1 };
    mocks.pagePresented = false;
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([unreadTail], { unread_count: 1, first_unread_message_id: 'm_tail_unread' }),
    );
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [readRevA, readRevB],
      next_before_id: null,
      next_after_id: 'm_tail_unread',
    });

    // 1. Start unfocused -> zero observers attached, zero mark-read calls sent.
    const view = mountChat(`/chat/${BOT_SESSION}?msg=m_a`);
    await act(async () => {
      for (let i = 0; i < 8; i += 1) await Promise.resolve();
    });
    expect(screen.getByText('Rewritten A')).toBeTruthy();
    expect(observed).toHaveLength(0);
    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // 2. Focus returns in the historical window (ordinary mark-read must NOT run; unseen tail stays unread).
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

    // Exactly ONE standalone request with `markRead: false` and NO `until_message_id`
    // (unseen tail stays unread; `inbox.markRead` is never called).
    expect(mocks.inbox.markRead).not.toHaveBeenCalled();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(mocks.api.markSessionRead).toHaveBeenCalledWith(BOT_SESSION, undefined, {
      handleError: false,
      seenRevisions: [
        { message_id: 'm_a', revision: 2 },
        { message_id: 'm_b', revision: 3 },
      ],
      markRead: false,
    });

    // Both since-lines STAY visible for the rest of this visit after sending.
    expect(document.querySelectorAll('[data-since-line]')).toHaveLength(2);

    // No duplicate send for the same revisions in this visit.
    act(() => {
      vi.advanceTimersByTime(5_000);
    });
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
  });

  const flushMicrotasks = () =>
    act(async () => {
      for (let i = 0; i < 8; i += 1) await Promise.resolve();
    });
  const revRow = (id: string) =>
    makeMsg(id, {
      text: `T ${id}`,
      revision: 2,
      revised_at: '2026-12-22T07:10:00Z',
      seen_revision: null,
    });
  const seeAll = (observed: ReturnType<typeof installObserverHarness>) => {
    act(() => {
      for (const o of observed) {
        if (!o.disconnected) {
          o.callback(
            [{ isIntersecting: true, target: o.target } as IntersectionObserverEntry],
            {} as IntersectionObserver,
          );
        }
      }
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
  };
  const allSentIds = () => [
    ...mocks.api.markSessionRead.mock.calls.flatMap((c) =>
      ((c[2] as { seenRevisions?: ShownRevisionEntry[] })?.seenRevisions ?? []).map(
        (e) => e.message_id,
      ),
    ),
    ...mocks.inbox.markRead.mock.calls.flatMap((c) =>
      ((c[2] as ShownRevisionEntry[] | undefined) ?? []).map((e) => e.message_id),
    ),
  ];

  it('B1 reports seen_revisions even while the open ordinary mark-read is still in flight', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    let done!: (v: boolean) => void;
    mocks.inbox.markRead.mockImplementation(
      () =>
        new Promise<boolean>((r) => {
          done = r;
        }),
    );
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([revRow('m1')], { unread_count: 1, first_unread_message_id: 'm1' }),
    );
    mountChat();
    await flushMicrotasks();
    expect(mocks.inbox.markRead).toHaveBeenCalledTimes(1);
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    await act(async () => {
      done(true);
    });
    await flushMicrotasks();
    expect(allSentIds()).toEqual(['m1']);
  });

  it('B2 reports seen_revisions even when the ordinary mark-read was refused', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    mocks.inbox.markRead.mockResolvedValue(false);
    mocks.inbox.unreadBySession = { [BOT_SESSION]: 1 };
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([revRow('m1')], { unread_count: 1, first_unread_message_id: 'm1' }),
    );
    mountChat();
    await flushMicrotasks();
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
    });
    await flushMicrotasks();
    expect(allSentIds()).toEqual(['m1']);
  });

  it('B3 flushes pending seen_revisions immediately on unmount and on session switch with the old session id', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    mocks.api.getSessionBootstrap.mockImplementation(async (sid: string) => ({
      ...makeBootstrap(sid === BOT_SESSION ? [revRow('m1')] : []),
      session: makeSession(sid),
    }));

    // 1. Unmount within the 1 s coalesce window -> flushes immediately.
    const view1 = mountChat();
    await flushMicrotasks();
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();
    view1.unmount();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(mocks.api.markSessionRead).toHaveBeenCalledWith(BOT_SESSION, undefined, {
      handleError: false,
      seenRevisions: [{ message_id: 'm1', revision: 2 }],
      markRead: false,
    });

    // 2. Session switch within the 1 s coalesce window -> flushes with OLD session id.
    observed.length = 0;
    mocks.api.markSessionRead.mockClear();
    let goTo!: (path: string) => void;
    function Switcher() {
      const navigate = useNavigate();
      goTo = navigate;
      return <ChatPage />;
    }
    render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<Switcher />} />
        </Routes>
      </MemoryRouter>,
    );
    await flushMicrotasks();
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();
    act(() => {
      goTo('/chat/ses_other');
    });
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(mocks.api.markSessionRead).toHaveBeenCalledWith(BOT_SESSION, undefined, {
      handleError: false,
      seenRevisions: [{ message_id: 'm1', revision: 2 }],
      markRead: false,
    });
  });

  it('B4 drains more than 20 shown revisions across consecutive batches after success', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    const rows = Array.from({ length: 25 }, (_, i) => revRow(`m_${i}`));
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap(rows));
    mountChat();
    await flushMicrotasks();
    expect(observed).toHaveLength(25);
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
    });
    await flushMicrotasks();
    act(() => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
    });
    await flushMicrotasks();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(2);
    expect(new Set(allSentIds()).size).toBe(25);
  });

  it('B4b drains all >20 shown revisions for the old session when switching away mid-coalesce', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    const rows = Array.from({ length: 25 }, (_, i) => revRow(`m_${i}`));
    mocks.api.getSessionBootstrap.mockImplementation(async (sid: string) => ({
      ...makeBootstrap(sid === BOT_SESSION ? rows : []),
      session: makeSession(sid),
    }));
    let goTo!: (path: string) => void;
    function Switcher() {
      goTo = useNavigate();
      return <ChatPage />;
    }
    render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<Switcher />} />
        </Routes>
      </MemoryRouter>,
    );
    await flushMicrotasks();
    seeAll(observed);
    act(() => {
      goTo('/chat/ses_other');
    });
    await flushMicrotasks();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(2);
    expect(
      mocks.api.markSessionRead.mock.calls.every((call) => call[0] === BOT_SESSION),
    ).toBe(true);
    expect(new Set(allSentIds().filter((id) => id.startsWith('m_'))).size).toBe(25);
  });

  it('B4c drains remaining >20 shown revisions for the old session after an ordinary mark-read settles post-switch', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    const rows = Array.from({ length: 25 }, (_, i) => revRow(`m_${i}`));
    mocks.api.getSessionBootstrap.mockImplementation(async (sid: string) => ({
      ...makeBootstrap(sid === BOT_SESSION ? rows : []),
      session: makeSession(sid),
    }));
    let resolveOrdinary!: (v: boolean) => void;
    mocks.inbox.markRead.mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          resolveOrdinary = resolve;
        }),
    );

    let goTo!: (path: string) => void;
    function Switcher() {
      goTo = useNavigate();
      return <ChatPage />;
    }
    const view = render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<Switcher />} />
        </Routes>
      </MemoryRouter>,
    );
    await flushMicrotasks();
    seeAll(observed);

    // Ordinary mark-read fires and claims the first 20 (cancelling the standalone timer).
    mocks.inbox.unreadBySession = { [BOT_SESSION]: 1 };
    view.rerender(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<Switcher />} />
        </Routes>
      </MemoryRouter>,
    );
    await flushMicrotasks();
    expect(mocks.inbox.markRead).toHaveBeenCalledTimes(1);

    // User switches away before ordinary mark-read finishes.
    act(() => {
      goTo('/chat/ses_other');
    });
    await flushMicrotasks();

    // Ordinary mark-read now succeeds -> remaining 5 drain to BOT_SESSION via standalone mark_read:false.
    await act(async () => {
      resolveOrdinary(true);
    });
    await flushMicrotasks();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(mocks.api.markSessionRead.mock.calls[0][0]).toBe(BOT_SESSION);
    expect(new Set(allSentIds().filter((id) => id.startsWith('m_'))).size).toBe(25);
  });

  it('B5 retries a failed standalone seen_revisions call silently on the next return to the window without looping', async () => {
    vi.useFakeTimers();
    const observed = installObserverHarness();
    mocks.api.markSessionRead.mockRejectedValueOnce(new Error('down'));
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([revRow('m1')]));
    const view = mountChat();
    await flushMicrotasks();
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
    });
    await flushMicrotasks();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).toBeNull();
    // No tight retry loop while staying on the window.
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);

    // Return to the window -> re-observes and retries once.
    const rerenderChat = () =>
      view.rerender(
        <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatPage />} />
          </Routes>
        </MemoryRouter>,
      );
    mocks.pagePresented = false;
    rerenderChat();
    mocks.pagePresented = true;
    rerenderChat();
    seeAll(observed);
    act(() => {
      vi.advanceTimersByTime(SEEN_REVISIONS_COALESCE_MS);
    });
    await flushMicrotasks();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(2);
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

  it('emits exact whole bodies for ordinary mark-read (never carrying mark_read) and standalone seen_revisions (exact seen_revisions + mark_read: false, no until_message_id)', async () => {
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

    // 1. Ordinary mark-read (switch off / no seen_revisions): whole body is `{}` (no `mark_read`).
    await sessionsApi.markSessionRead('ses_1', undefined, { handleError: false });
    expect(postJson).toHaveBeenLastCalledWith(
      '/api/sessions/ses_1/mark-read',
      {},
      { handleError: false },
    );

    // 2. Ordinary mark-read carrying seen_revisions (capped at 20): carries `seen_revisions` and NEVER `mark_read`.
    const twentyFive: ShownRevisionEntry[] = Array.from({ length: 25 }, (_, i) => ({
      message_id: `m_${i + 1}`,
      revision: 2,
    }));
    await sessionsApi.markSessionRead('ses_1', undefined, {
      handleError: false,
      seenRevisions: twentyFive,
    });
    expect(postJson).toHaveBeenLastCalledWith(
      '/api/sessions/ses_1/mark-read',
      { seen_revisions: twentyFive.slice(0, 20) },
      { handleError: false },
    );

    // 3. Standalone seen_revisions-only call: exact `{ seen_revisions, mark_read: false }` with NO `until_message_id`.
    await sessionsApi.markSessionRead('ses_1', 'ignored_id', {
      handleError: false,
      seenRevisions: [{ message_id: 'm_2', revision: 3 }],
      markRead: false,
    });
    expect(postJson).toHaveBeenLastCalledWith(
      '/api/sessions/ses_1/mark-read',
      {
        seen_revisions: [{ message_id: 'm_2', revision: 3 }],
        mark_read: false,
      },
      { handleError: false },
    );
  });

  it('counts a restore over a withdrawn row (no bubble) as watched via the row element, suppressing since-line and reporting seen_revisions', async () => {
    vi.useFakeTimers();
    const withdrawnRow = makeMsg('m_w', {
      text: '',
      revision: 4,
      revised_at: '2026-12-23T04:13:00Z',
      withdrawn: true,
      read_at: '2026-12-23T04:12:00Z',
      seen_revision: 1,
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([withdrawnRow]));
    const view = mountChat();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // Give the scroller and withdrawn row (which has NO [data-message-bubble]) visible rects.
    const scroller = view.container.querySelector('[data-testid="chat-transcript"]') as HTMLElement;
    const rowEl = view.container.querySelector('[data-message-id="m_w"]') as HTMLElement;
    expect(rowEl).not.toBeNull();
    expect(rowEl.querySelector('[data-message-bubble]')).toBeNull();
    scroller.getBoundingClientRect = () => new DOMRect(0, 0, 390, 700);
    rowEl.getBoundingClientRect = () => new DOMRect(0, 120, 350, 40);

    // Live restore lands (rev 5, non-withdrawn, read_at < revised_at, seen_revision: 1).
    act(() => {
      mocks.events?.onMessageUpdated?.(
        makeMsg('m_w', {
          text: 'Restored v3 words',
          revision: 5,
          revised_at: '2026-12-23T04:13:36Z',
          withdrawn: false,
          read_at: '2026-12-23T04:12:00Z',
          seen_revision: 1,
        }),
      );
    });

    // No since-line because the withdrawn row itself was in the viewport when the restore landed.
    expect(view.container.querySelector('[data-message-id="m_w"] [data-since-line]')).toBeNull();
    // And standalone seen_revisions still flushes rev 5 with mark_read: false after coalesce.
    await act(async () => {
      vi.advanceTimersByTime(1_050);
      await Promise.resolve();
    });
    expect(mocks.api.markSessionRead).toHaveBeenCalledWith(BOT_SESSION, undefined, {
      handleError: false,
      seenRevisions: [{ message_id: 'm_w', revision: 5 }],
      markRead: false,
    });
  });

  it('omits held_revision on a typed reply below a revision_successor row (newest Bot row has no revision)', async () => {
    const restoredBot = makeMsg('m1', {
      text: 'Restored v3',
      revision: 3,
      revised_at: '2026-12-23T03:58:00Z',
      seen_revision: 3,
    });
    const userReply = makeMsg('u1', {
      author: 'user',
      type: 'user',
      source: 'user',
      text: '先上一半',
      revision: undefined,
    });
    const successor = makeMsg('m1_succ', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '复验提前做完了，通过。',
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([restoredBot, userReply, successor]),
    );
    mountChat();
    await screen.findByText('复验提前做完了，通过。');

    mocks.apiFetch.mockClear();
    await act(async () => {
      await mocks.composer!.onSend('Typed below successor', [], [], undefined);
    });
    const body = postedMessagesBody(0);
    expect('held_revision' in (body.metadata as Record<string, unknown>)).toBe(false);
  });

  it('keeps the since-line when a user row is ABOVE and an ordinary output is BELOW (red for any-user or any-later-row)', async () => {
    const userAbove = makeMsg('u0', {
      author: 'user',
      type: 'user',
      source: 'user',
      text: 'Question above',
      created_at: '2026-12-22T06:00:00Z',
      delivered_at: '2026-12-22T06:00:00Z',
    });
    const revMsg = makeMsg('m1', {
      text: 'Rewritten words',
      revision: 3,
      revised_at: '2026-12-22T07:10:00Z',
      seen_revision: 1,
      content: { quick_replies: ['A', 'B'] },
    });
    const outputBelow = makeMsg('o1', {
      type: 'output',
      text: 'Aside below',
      created_at: '2026-12-22T07:30:00Z',
      delivered_at: '2026-12-22T07:30:00Z',
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([userAbove, revMsg, outputBelow]),
    );
    const view = mountChat();
    await screen.findByText('Aside below');
    expect(view.container.querySelectorAll('[data-message-id="m1"] [data-since-line]')).toHaveLength(1);
  });

  it('hides the since-line while a send is pending and restores it when the send is refused', async () => {
    const revMsg = makeMsg('m1', {
      text: 'Rewritten words',
      revision: 3,
      revised_at: '2026-12-22T07:10:00Z',
      seen_revision: 1,
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([revMsg]));
    const view = mountChat();
    await screen.findByText('Rewritten words');
    const lineCount = () =>
      view.container.querySelectorAll('[data-message-id="m1"] [data-since-line]').length;
    expect(lineCount()).toBe(1);

    let refuse!: (r: Response) => void;
    const defaultApiFetch = mocks.apiFetch.getMockImplementation()!;
    mocks.apiFetch.mockImplementation((url: string, init?: { method?: string; body?: string }) => {
      if (init?.method === 'POST' && String(url).includes('/messages')) {
        return new Promise<Response>((resolve) => {
          refuse = resolve;
        });
      }
      return defaultApiFetch(url, init);
    });
    let sent!: Promise<unknown>;
    act(() => {
      sent = Promise.resolve(mocks.composer!.onSend('My reply', [], [], undefined));
    });
    await act(async () => {
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
    });
    expect(lineCount()).toBe(0);

    await act(async () => {
      refuse(new Response(JSON.stringify({ error: 'temporary' }), { status: 503 }));
      await sent;
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
    });
    expect(lineCount()).toBe(1);
  });

  it.each([true, false])(
    'tap on a revision_successor (switch=%s) sends exact plain body without held_revision',
    async (reviseOn) => {
      mocks.reviseLatest = reviseOn;
      const revMsg = makeMsg('m1', {
        text: 'Restored v3',
        revision: 3,
        revised_at: '2026-12-22T07:10:00Z',
        seen_revision: 1,
      });
      const userReply = makeMsg('u1', {
        author: 'user',
        type: 'user',
        source: 'user',
        text: 'First reply',
        created_at: '2026-12-22T07:19:00Z',
        delivered_at: '2026-12-22T07:19:00Z',
      });
      const successor = makeMsg('s1', {
        type: 'output',
        revision: undefined,
        revision_successor: true,
        text: 'Newer words',
        content: { quick_replies: ['C', 'D'] },
        created_at: '2026-12-22T07:20:00Z',
        delivered_at: '2026-12-22T07:20:00Z',
      });
      mocks.api.getSessionBootstrap.mockResolvedValue(
        makeBootstrap([revMsg, userReply, successor]),
      );
      mountChat();
      const button = await screen.findByRole('button', { name: 'C' });
      await act(async () => {
        fireEvent.click(button);
      });
      expect(postedMessagesBody(0)).toEqual({
        text: 'C',
        metadata: {
          quick_reply_for: 's1',
          client_message_id: expect.any(String),
        },
      });
    },
  );

  it('live revision_successor arriving in a running Turn keeps the thinking dots of the main chat, marks nothing read, and reflects later chosen lock', async () => {
    const runningTurn: SessionRuntimeState = {
      ...idleTurnState,
      in_flight: true,
      foreground: 'running',
    };
    mocks.api.getTurnState.mockResolvedValue(runningTurn);
    const revMsg = makeMsg('m1', {
      text: 'Restored v3',
      revision: 3,
      revised_at: '2026-12-22T07:10:00Z',
      seen_revision: 1,
    });
    const userReply = makeMsg('u1', {
      author: 'user',
      type: 'user',
      source: 'user',
      text: 'First reply',
      created_at: '2026-12-22T07:19:00Z',
      delivered_at: '2026-12-22T07:19:00Z',
    });
    const successor = makeMsg('s1', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: 'Newer words',
      content: { quick_replies: ['C', 'D'] },
      created_at: '2026-12-22T07:20:00Z',
      delivered_at: '2026-12-22T07:20:00Z',
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(
      makeBootstrap([revMsg, userReply], { turn_state: runningTurn }),
    );
    const view = mountChat();
    await screen.findByText('Restored v3');
    await act(async () => {
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
    });
    const dotsBefore = view.container.querySelectorAll('.vr-typing-dot').length;
    // That its partner works is told in the main chat, not in a topic.
    expect(dotsBefore > 0).toBe(kind === 'main');

    act(() => {
      mocks.events?.onMessageNew?.(successor);
    });
    await screen.findByText('Newer words');
    expect(view.container.querySelectorAll('.vr-typing-dot').length).toBe(dotsBefore);
    expect(mocks.composer!.busy).toBe(kind === 'main');
    expect(mocks.inbox.markRead).not.toHaveBeenCalled();

    // Chosen lock updated elsewhere keeps mint bubble and disables buttons.
    act(() => {
      mocks.events?.onMessageUpdated?.({
        ...successor,
        content: { quick_replies: ['C', 'D'], quick_reply_chosen: 'D' },
      });
    });
    expect((screen.getByRole('button', { name: 'C' }) as HTMLButtonElement).disabled).toBe(true);
    expect(
      view.container.querySelector('[data-message-id="s1"] [data-message-bubble]')!.className,
    ).toContain('bg-mint');
  });

  it('wires live message.updated revision raises through ChatPage to trigger rewrite wash only when revise_latest is on and clears after commit', async () => {
    const origAnimate = Element.prototype.animate;
    const origGetAnimations = Element.prototype.getAnimations;
    Element.prototype.animate = (() => ({
      id: '',
      playState: 'running',
      currentTime: 0,
      cancel() {},
      finish() {},
      finished: new Promise(() => {}),
    })) as unknown as typeof Element.prototype.animate;
    Element.prototype.getAnimations = () => [];
    try {
      const rev1 = makeMsg('m_live_rev', {
        text: '初始段落。\n\n旧的第二段。',
        revision: 1,
        seen_revision: 1,
      });
      const rev2 = makeMsg('m_live_rev', {
        text: '初始段落。\n\n新的第二段。',
        revision: 2,
        revised_at: '2026-12-23T05:00:00Z',
        seen_revision: 1,
      });
      mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([rev1]));

      const makeRect = (left: number, top: number, width: number, height: number): DOMRect => ({
        left,
        top,
        right: left + width,
        bottom: top + height,
        width,
        height,
        x: left,
        y: top,
        toJSON: () => ({}),
      });
      // 1. Switch ON: live SSE message.updated raising revision triggers rewrite wash on changed block only.
      mocks.reviseLatest = true;
      const viewOn = mountChat();
      await screen.findByText('旧的第二段。');
      const scrollerOn = viewOn.container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
      const rowOn = viewOn.container.querySelector<HTMLElement>('[data-message-id="m_live_rev"]')!;
      scrollerOn.getBoundingClientRect = () => makeRect(0, 0, 390, 700);
      rowOn.getBoundingClientRect = () => makeRect(0, 100, 350, 120);
      act(() => {
        mocks.events?.onMessageUpdated?.(rev2);
      });
      await screen.findByText('新的第二段。');
      expect(
        viewOn.container.querySelectorAll('[data-message-id="m_live_rev"] [data-rewrite-wash]'),
      ).toHaveLength(1);
      expect(viewOn.container.querySelectorAll('[data-rewrite-ghost="m_live_rev"]')).toHaveLength(1);
      // After commit, liveRevisionsRef is cleared: a follow-up equal-revision update starts no new swap.
      act(() => {
        mocks.events?.onMessageUpdated?.({ ...rev2, seen_revision: 2 });
      });
      expect(viewOn.container.querySelectorAll('[data-rewrite-ghost="m_live_rev"]')).toHaveLength(1);
      viewOn.unmount();

      // 2. Switch OFF: same live SSE message.updated on an on-screen row triggers NO wash and NO ghost.
      mocks.reviseLatest = false;
      const viewOff = mountChat();
      await screen.findByText('旧的第二段。');
      const scrollerOff = viewOff.container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
      const rowOff = viewOff.container.querySelector<HTMLElement>('[data-message-id="m_live_rev"]')!;
      scrollerOff.getBoundingClientRect = () => makeRect(0, 0, 390, 700);
      rowOff.getBoundingClientRect = () => makeRect(0, 100, 350, 120);
      act(() => {
        mocks.events?.onMessageUpdated?.(rev2);
      });
      await screen.findByText('新的第二段。');
      expect(
        viewOff.container.querySelectorAll('[data-message-id="m_live_rev"] [data-rewrite-wash]'),
      ).toHaveLength(0);
      expect(viewOff.container.querySelectorAll('[data-rewrite-ghost]')).toHaveLength(0);
      viewOff.unmount();
    } finally {
      Element.prototype.animate = origAnimate;
      Element.prototype.getAnimations = origGetAnimations;
    }
  });
});
