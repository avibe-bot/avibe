/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type {
  SessionRuntimeState,
  VibeAgentBrief,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import type { HoldToTalkOptions } from '../voice/useHoldToTalk';
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { forgetSessionUnacknowledgedSends } from '../../lib/unacknowledgedSends';

// Wiring test: mounts ChatPage with the REAL Compose + REAL Composer (mocking
// useHoldToTalk) to verify the wiring from ChatPage.readHeldRevisions -> Composer
// -> useHoldToTalk -> ChatPage.sendMessage POST body:
// 1. Hold-to-talk captures v1 at press, v2 lands while talking, send posts v1.
// 2. Hold-to-talk "Edit" lands words in draft; v3 lands; Send posts v3 (typed, no input:'voice').
// 3. Switch off: hold-to-talk and typed sends post exact today bodies without held_revision.

vi.hoisted(() => {
  Range.prototype.getBoundingClientRect = () => new DOMRect();
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: () => ({
      matches: false,
      media: '',
      onchange: null,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
      dispatchEvent() {
        return false;
      },
    }),
  });
});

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
  inbox: {
    unreadBySession: {} as Record<string, number>,
    markRead: vi.fn(),
  },
  events: null as null | {
    onMessageUpdated?: (message: WorkbenchMessage) => void;
    onMessageNew?: (message: WorkbenchMessage) => void;
  },
  holdOptions: null as HoldToTalkOptions | null,
  reviseLatest: true,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/avibeFetch')>()),
  primeCloudToken: vi.fn(),
}));

vi.mock('../voice/useHoldToTalk', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../voice/useHoldToTalk')>()),
  useHoldToTalk: (options: HoldToTalkOptions) => {
    mocks.holdOptions = options;
    return {
      phase: 'idle' as const,
      over: 'home' as const,
      settleFor: null,
      interruptReason: null,
      text: '',
      stash: '',
      editText: '',
      setEditText: vi.fn(),
      seconds: 0,
      progress: 0,
      ringDurationMs: null,
      outcome: null,
      canUndoCancel: false,
      geo: null,
      pointer: 'mouse' as const,
      available: true,
      holdable: true,
      canRetry: false,
      liveUnavailable: false,
      captureState: 'live' as const,
      level: { set: vi.fn(), reset: vi.fn(), read: () => 0 },
      cancelSettling: null,
      attachSurface: vi.fn(),
      bind: {
        onPointerDown: vi.fn(),
        onPointerMove: vi.fn(),
        onPointerUp: vi.fn(),
        onPointerCancel: vi.fn(),
        onLostPointerCapture: vi.fn(),
        onContextMenu: vi.fn(),
        onClick: vi.fn(),
        style: undefined,
      },
      sendInterrupted: vi.fn(),
      sendLocked: vi.fn(),
      cancelLocked: vi.fn(),
      editLocked: vi.fn(),
      undoCancel: vi.fn(),
      sendEdited: vi.fn(),
      cancelEdit: vi.fn(),
      startLocked: vi.fn(),
      retry: vi.fn(),
      discard: vi.fn(),
      dismiss: vi.fn(),
    };
  },
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    remote: false,
    instanceRole: 'owner',
    readerPrincipal: 'local',
    reviseLatest: mocks.reviseLatest,
    capabilities: {
      can_chat: true,
      can_manage_instance: false,
      can_use_show_pages: false,
      can_use_system: false,
      can_use_vault_secrets: false,
      can_manage_bots: true,
    },
  }),
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: () => undefined,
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
  usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn(), resolveLocal: vi.fn() }),
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: () => null,
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: () => null,
}));

vi.mock('./useSessionActions', () => ({
  useSessionActions: () => ({
    actions: [],
    archiveDialog: null,
    requestArchive: () => {},
    canArchive: false,
  }),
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

import { ChatPage } from './ChatPage';
import { describeInRooms, testRoom } from './rooms.testkit';
import { DeferredMentionEditor } from './deferredMentionEditor';

let room = testRoom('main', 'ses_bot_pm');
let BOT_SESSION = room.id;

const defaultAgents: VibeAgentBrief[] = [
  {
    id: 'agt-codex',
    name: 'codex',
    backend: 'codex',
    model: 'gpt-5',
    reasoning_effort: 'medium',
    description: '',
    enabled: true,
    is_default: true,
  },
];

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const makeSession = (): WorkbenchSession => ({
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
  metadata: room.kind === 'main' ? { kind: 'bot' } : {},
  ...room.fields,
});

const makeBotMsg = (revision: number, text: string): WorkbenchMessage => ({
  id: 'm1',
  scope_id: 'scope_bot_pm',
  session_id: BOT_SESSION,
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: 'PM',
  text,
  content: {},
  metadata: {},
  created_at: '2026-12-22T07:40:00Z',
  delivered_at: '2026-12-22T07:40:00Z',
  read_at: '2026-12-22T07:40:00Z',
  revision,
  revised_at: `2026-12-22T07:4${revision}:00Z`,
  seen_revision: revision,
});

function postedMessageBodies(): Array<{ text: string; metadata: Record<string, unknown> }> {
  return mocks.apiFetch.mock.calls
    .filter(
      ([url, init]) =>
        (init as { method?: string } | undefined)?.method === 'POST' &&
        String(url).includes('/messages'),
    )
    .map(([, init]) => JSON.parse((init as { body: string }).body) as { text: string; metadata: Record<string, unknown> });
}

describeInRooms('ChatPage + real Composer revise-latest voice held_revision', ['main', 'topic'], 'ses_bot_pm', (entered) => {
  room = entered;
  BOT_SESSION = entered.id;
}, () => {
  beforeAll(async () => {
    await DeferredMentionEditor.preload();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.reviseLatest = true;
    mocks.events = null;
    mocks.holdOptions = null;
    setLocalSnapshotPrincipal('local');
    forgetSessionUnacknowledgedSends(BOT_SESSION);
    if (typeof CSS === 'undefined' || !CSS.escape) {
      vi.stubGlobal('CSS', { escape: (s: string) => s });
    }
    Element.prototype.scrollIntoView = vi.fn();
    Range.prototype.getBoundingClientRect = () => new DOMRect();
    Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: vi.fn(() => ({
        matches: false,
        media: '',
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });

    mocks.api.connectWorkbenchEvents.mockImplementation((handlers) => {
      mocks.events = handlers;
      return () => {};
    });
    mocks.api.getCachedSessionDraft.mockReturnValue(null);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({});
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
    mocks.api.markSessionRead.mockResolvedValue({
      updated: 0,
      unread_counts: {},
      unread_by_session: {},
    });
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
    mocks.api.onSessionArchived.mockReturnValue(() => {});
    mocks.api.probeShowPageAccess.mockResolvedValue({ ok: false });
    mocks.api.reconcileSessionDraftAfterSend.mockResolvedValue(undefined);
    mocks.api.recoverSessionDraftAfterRejectedSend.mockResolvedValue(undefined);
    mocks.api.setSessionDraft.mockResolvedValue(undefined);
    mocks.inbox.markRead.mockResolvedValue(true);
    mocks.apiFetch.mockImplementation(async (url: string, init?: { method?: string; body?: string }) => {
      if (url === '/api/asr/status') {
        return new Response(JSON.stringify({ available: true }), { status: 200 });
      }
      const parsed = init?.body ? JSON.parse(init.body) : {};
      return new Response(
        JSON.stringify({
          id: 'msg_sent_1',
          scope_id: 'scope_bot_pm',
          session_id: BOT_SESSION,
          platform: 'avibe',
          author: 'user',
          type: 'user',
          source: 'user',
          text: parsed.text ?? 'sent',
          metadata: parsed.metadata ?? {},
          created_at: '2026-12-22T07:50:00Z',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    });
  });

  afterEach(() => {
    forgetSessionUnacknowledgedSends(BOT_SESSION);
    cleanup();
  });

  function mountWith(...msgs: WorkbenchMessage[]) {
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session: makeSession(),
      capabilities: { can_chat: true },
      agents: defaultAgents,
      default_agent_name: 'codex',
      config: { ui: { show_agent_activity: false } },
      messages: msgs,
      queued: [],
      next_after_id: null,
      next_before_id: null,
      draft: { text: '', updated_at: null },
      turn_state: idleTurnState,
      unread_count: 0,
      first_unread_message_id: null,
    });
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: msgs,
      next_before_id: null,
      next_after_id: null,
    });
    return render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>,
    );
  }

  it('sends press-captured v1 on hold-to-talk send after v2 lands, and sends v3 (typed) after Edit -> Send', async () => {
    mountWith(makeBotMsg(1, 'Initial v1 reply'));
    await screen.findByText('Initial v1 reply');
    expect(mocks.holdOptions?.sendMetadata).toBeDefined();

    // 1. Press at v1 -> capture sendMetadata synchronously.
    const capturedAtPress = mocks.holdOptions!.sendMetadata!();
    expect(capturedAtPress).toEqual({
      held_revision: { message_id: 'm1', revision: 1 },
    });

    // Rewrite v2 lands while talking.
    act(() => {
      mocks.events?.onMessageUpdated?.(makeBotMsg(2, 'Rewritten v2 reply'));
    });
    await screen.findByText('Rewritten v2 reply');

    // Release -> useHoldToTalk invokes send with press-captured metadata.
    await act(async () => {
      await mocks.holdOptions!.send('Spoken at v1', { input: 'voice', ...capturedAtPress });
    });
    let bodies = postedMessageBodies();
    expect(bodies).toHaveLength(1);
    expect(bodies[0].text).toBe('Spoken at v1');
    expect(bodies[0].metadata).toEqual({
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
      client_message_id: expect.any(String),
    });

    // 2. "Edit" puts spoken words into the draft -> rewrite v3 lands -> clicking Send posts v3 as a typed reply.
    mocks.apiFetch.mockClear();
    act(() => {
      mocks.holdOptions!.onEdit?.('Edited spoken words');
    });
    act(() => {
      mocks.events?.onMessageUpdated?.(makeBotMsg(3, 'Rewritten v3 reply'));
    });
    await screen.findByText('Rewritten v3 reply');

    const sendButton = await waitFor(() => {
      const btn = screen.getByRole('button', { name: 'chat.compose.send' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
      return btn;
    });
    await act(async () => {
      fireEvent.click(sendButton);
    });
    bodies = postedMessageBodies();
    expect(bodies).toHaveLength(1);
    expect(bodies[0].text).toBe('Edited spoken words');
    expect(bodies[0].metadata).toEqual({
      held_revision: { message_id: 'm1', revision: 3 },
      client_message_id: expect.any(String),
    });
    expect('input' in bodies[0].metadata).toBe(false);
  });

  it('tells of every message as it stood at the press, not as it stands when the words are ready', async () => {
    const above = (revision: number) => ({ ...makeBotMsg(revision, `Above ${revision}`), id: 'm0', created_at: '2026-12-22T07:30:00Z' });
    mountWith(above(1), makeBotMsg(1, 'Newest'));
    await screen.findByText('Above 1');
    const atPress = mocks.holdOptions!.sendMetadata!();
    act(() => { mocks.events?.onMessageUpdated?.(above(2)); });
    await screen.findByText('Above 2');
    await act(async () => { await mocks.holdOptions!.send('Spoken', { input: 'voice', ...atPress }); });
    expect(postedMessageBodies()[0].metadata).toMatchObject({
      held_revision: { message_id: 'm1', revision: 1 },
      held_revisions: [{ message_id: 'm0', revision: 1 }],
    });
    // Nothing was seen at the press: nothing is said of what stands there now.
    mocks.apiFetch.mockClear();
    await act(async () => { await mocks.holdOptions!.send('Spoken again', { input: 'voice' }); });
    expect(postedMessageBodies()[0].metadata).not.toHaveProperty('held_revisions');
  });

  it('keeps whole request bodies identical to today when revise_latest is off (hold-to-talk and Edit -> Send)', async () => {
    mocks.reviseLatest = false;
    mountWith(makeBotMsg(2, 'Rewritten v2 reply'));
    await screen.findByText('Rewritten v2 reply');

    // Switch off: press captures nothing.
    expect(mocks.holdOptions!.sendMetadata?.()).toBeUndefined();
    await act(async () => {
      await mocks.holdOptions!.send('Spoken with switch off', { input: 'voice' });
    });
    let bodies = postedMessageBodies();
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toEqual({
      text: 'Spoken with switch off',
      metadata: {
        input: 'voice',
        client_message_id: expect.any(String),
      },
    });

    // Edit -> Send with switch off -> exact typed body without held_revision.
    mocks.apiFetch.mockClear();
    act(() => {
      mocks.holdOptions!.onEdit?.('Edited with switch off');
    });
    const sendButton = await waitFor(() => {
      const btn = screen.getByRole('button', { name: 'chat.compose.send' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
      return btn;
    });
    await act(async () => {
      fireEvent.click(sendButton);
    });
    bodies = postedMessageBodies();
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toEqual({
      text: 'Edited with switch off',
      metadata: {
        client_message_id: expect.any(String),
      },
    });
  });
});
