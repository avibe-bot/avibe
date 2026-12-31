/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type {
  SessionRuntimeState,
  VibeAgentBrief,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import {
  fenceWindowAgainstHeld,
  isSinceLineDue,
  latestHeldBotRevision,
} from '../../lib/messageRevision';
import { mergeById } from '../../lib/transcriptOrder';
import { forgetSessionUnacknowledgedSends } from '../../lib/unacknowledgedSends';

const mocks = vi.hoisted(() => ({
  api: {
    cancelSession: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    forkSession: vi.fn(),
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
  reviseLatest: false,
  pagePresented: true,
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  readerPrincipal: 'local' as string | null,
  composer: null as ComposerProps | null,
  transcriptFollowingTailRef: null as React.MutableRefObject<boolean> | null,
  transcriptOnReloadLatest: null as (() => Promise<boolean>) | null,
  askInNewSession: undefined as ((text: string) => void) | undefined,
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
      const [draft, setDraft] = useState(props.initialDraft ?? '');
      useImperativeHandle(props.ref, () => ({
        restoreUnsent: () => true,
        canRestoreUnsent: () => true,
        withdrawUnsent: () => true,
      }));
      return (
        <input
          data-testid="composer-input"
          value={draft}
          onChange={(e) => {
            setDraft(e.target.value);
            props.onDraftChange?.(e.target.value);
          }}
        />
      );
    },
  };
});

vi.mock('./ChatTranscript', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ChatTranscript')>();
  return {
    ...actual,
    Transcript: (props: Parameters<typeof actual.Transcript>[0]) => {
      mocks.transcriptFollowingTailRef = props.followingTailRef;
      mocks.transcriptOnReloadLatest = props.onReloadLatest ?? null;
      mocks.askInNewSession = props.onAskInNewSession;
      return (
        <div data-testid="transcript-rows">
          {props.messages.map((m) => (
            <div
              key={m.id}
              data-testid={`msg-${m.id}`}
              data-revision={m.revision ?? ''}
              data-withdrawn={m.withdrawn ? 'true' : 'false'}
              data-seen-revision={m.seen_revision ?? ''}
              data-since-due={isSinceLineDue(m, mocks.reviseLatest) ? 'true' : 'false'}
              data-quick-replies={JSON.stringify((m.content as Record<string, unknown>)?.quick_replies ?? [])}
            >
              {String((m.content as Record<string, unknown>)?.text ?? m.text ?? '')}
            </div>
          ))}
        </div>
      );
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
    content: { text: `Body ${id}` },
    metadata: {},
    timestamp: over.timestamp ?? over.created_at ?? '2026-12-22T07:00:00Z',
    created_at: '2026-12-22T07:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    delivered_at: over.delivered_at ?? over.created_at ?? '2026-12-22T07:00:00Z',
    read_at: '2026-12-22T07:01:00Z',
    ...over,
  };
}

function makeBootstrap(messages: WorkbenchMessage[]) {
  return {
    session: makeSession(),
    capabilities: { can_chat: true },
    messages,
    next_before_id: null,
    turn_state: idleTurnState,
    queue: [],
    draft: { text: '' },
    agents: defaultAgents,
    default_agent_name: 'codex',
    prefs: { show_agent_activity: false },
  };
}

beforeEach(() => {
  setLocalSnapshotPrincipal('local');
  mocks.reviseLatest = false;
  mocks.pagePresented = true;
  mocks.composer = null;
  mocks.transcriptFollowingTailRef = null;
  mocks.transcriptOnReloadLatest = null;
  mocks.inbox.unreadBySession = {};
  mocks.api.connectWorkbenchEvents.mockReturnValue(() => {});
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getWorkbenchPrefs.mockResolvedValue({});
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.probeShowPageAccess.mockResolvedValue({ allowed: true });
  mocks.api.listSessionQueue.mockResolvedValue([]);
  mocks.api.markSessionRead.mockResolvedValue({ ok: true });
  mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
  mocks.api.listSessionMessages.mockResolvedValue({ messages: [], next_before_id: null });
  mocks.apiFetch.mockImplementation(async (_url: string, init?: RequestInit) => {
    const parsed = typeof init?.body === 'string' ? JSON.parse(init.body) as { text?: string; metadata?: Record<string, unknown> } : {};
    return new Response(
      JSON.stringify(
        makeMsg('msg_user_1', {
          author: 'user',
          type: 'user',
          source: 'user',
          text: parsed.text ?? '',
          content: { text: parsed.text ?? '' },
          metadata: parsed.metadata ?? {},
          created_at: '2026-12-22T07:07:00Z',
        }),
      ),
      {
        status: 201,
        headers: { 'Content-Type': 'application/json' },
      },
    );
  });
});

afterEach(() => {
  cleanup();
  forgetSessionUnacknowledgedSends(BOT_SESSION);
  vi.clearAllMocks();
});

describe('mergeById & fenceWindowAgainstHeld when held rows lack revision fields', () => {
  it('replaces revision-less held rows with re-read revision, text, withdrawn mark (result and output), quick_replies, and seen_revision', () => {
    const heldResult = makeMsg('m_res', {
      content: { text: 'v1 text', quick_replies: ['Old button'] },
      read_at: '2026-12-22T07:01:00Z',
    });
    const heldWithdrawnResult = makeMsg('m_wd_res', {
      created_at: '2026-12-22T07:00:10Z',
      content: { text: 'to be withdrawn' },
    });
    const heldWithdrawnOutput = makeMsg('m_wd_out', {
      type: 'output',
      created_at: '2026-12-22T07:00:20Z',
      content: { text: '' },
    });

    const freshResult = makeMsg('m_res', {
      revision: 2,
      revised_at: '2026-12-22T07:05:00Z',
      seen_revision: 2,
      withdrawn: false,
      content: { text: 'v2 text', quick_replies: ['New button'] },
      read_at: '2026-12-22T07:01:00Z',
    });
    const freshWithdrawnResult = makeMsg('m_wd_res', {
      created_at: '2026-12-22T07:00:10Z',
      revision: 2,
      revised_at: '2026-12-22T07:06:00Z',
      withdrawn: true,
      content: { text: '' },
    });
    const freshWithdrawnOutput = makeMsg('m_wd_out', {
      type: 'output',
      created_at: '2026-12-22T07:00:20Z',
      revised_at: '2026-12-22T07:06:00Z',
      withdrawn: true,
      content: { text: '' },
    });

    const merged = mergeById(
      [heldResult, heldWithdrawnResult, heldWithdrawnOutput],
      [freshResult, freshWithdrawnResult, freshWithdrawnOutput],
    );
    expect(merged.map((m) => m.id)).toEqual(['m_res', 'm_wd_res', 'm_wd_out']);
    expect(merged[0]).toMatchObject({
      revision: 2,
      seen_revision: 2,
      content: { text: 'v2 text', quick_replies: ['New button'] },
    });
    expect(isSinceLineDue(merged[0], true)).toBe(false);
    expect(merged[1]).toMatchObject({ revision: 2, withdrawn: true });
    expect(merged[2]).toMatchObject({ withdrawn: true, revised_at: '2026-12-22T07:06:00Z' });
    expect(latestHeldBotRevision(merged, { reviseLatestEnabled: true, historicalWindow: false })).toEqual({
      message_id: 'm_wd_res',
      revision: 2,
    });

    // PetPage's fenceWindowAgainstHeld adopts the same fields when held rows lack revisions.
    const fenced = fenceWindowAgainstHeld(
      [heldResult, heldWithdrawnResult, heldWithdrawnOutput],
      [freshResult, freshWithdrawnResult, freshWithdrawnOutput],
    );
    expect(fenced[0].revision).toBe(2);
    expect(fenced[0].seen_revision).toBe(2);
    expect(fenced[1].withdrawn).toBe(true);
    expect(fenced[2].withdrawn).toBe(true);
  });

  it('never lets a stale read with withdrawn overwrite a held row at a newer revision', () => {
    const heldNewer = makeMsg('m_live', {
      revision: 3,
      withdrawn: false,
      content: { text: 'live revision 3' },
    });
    const staleWithdrawn = makeMsg('m_live', {
      revision: 2,
      withdrawn: true,
      revised_at: '2026-12-22T07:05:00Z',
      content: { text: '' },
    });
    const revisionlessWithdrawn = makeMsg('m_live', {
      withdrawn: true,
      content: { text: '' },
    });

    const afterStale = mergeById([heldNewer], [staleWithdrawn]);
    expect(afterStale[0]).toBe(heldNewer);
    expect(afterStale[0].withdrawn).toBe(false);
    expect(afterStale[0].revision).toBe(3);

    const afterRevisionless = mergeById([heldNewer], [revisionlessWithdrawn]);
    expect(afterRevisionless[0]).toBe(heldNewer);
    expect(afterRevisionless[0].withdrawn).toBe(false);
    expect(afterRevisionless[0].revision).toBe(3);
  });
});

function mountChat(initialEntry = `/chat/${BOT_SESSION}`) {
  const view = render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/chat/:sessionId" element={<ChatPage />} />
      </Routes>
    </MemoryRouter>,
  );
  return {
    ...view,
    setReviseLatest(next: boolean) {
      mocks.reviseLatest = next;
      view.rerender(
        <MemoryRouter initialEntries={[initialEntry]}>
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatPage />} />
          </Routes>
        </MemoryRouter>,
      );
    },
  };
}

// From a partner's room the same button begins a new topic (ChatPage.partnerTopic.test.tsx).
describeInRooms('asking about a passage in a new Session', ['ordinary'], 'ses_pm', (entered) => {
  room = entered;
  BOT_SESSION = entered.id;
}, () => {
  it.each([
    ['opens the fork while this browser holds the quote the server did not store', '> quoted ', true],
    ['stays when the quote was kept nowhere', null, false],
  ])('%s', async (_name, held, opens) => {
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([makeMsg('m1')]));
    mocks.api.forkSession.mockResolvedValue(makeSession('ses_fork'));
    mocks.api.setSessionDraft.mockResolvedValue({ ok: false });
    mocks.api.getCachedSessionDraft.mockImplementation((id: string) => (id === 'ses_fork' ? held : null));
    mountChat();
    await screen.findByTestId('msg-m1');
    await act(async () => { mocks.askInNewSession?.('quoted'); });
    await waitFor(() => expect(mocks.api.setSessionDraft).toHaveBeenCalledWith('ses_fork', expect.stringContaining('quoted')));
    expect(mocks.api.getSessionBootstrap.mock.calls.some(([id]) => id === 'ses_fork')).toBe(opens);
  });
});

describeInRooms('ChatPage in-place turnover when revise_latest changes', ['main', 'topic'], 'ses_pm', (entered) => {
  room = entered;
  BOT_SESSION = entered.id;
}, () => {
  it('makes zero extra listSessionMessages calls on first mount whether switch starts off or on', async () => {
    mocks.reviseLatest = false;
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([makeMsg('m1')]));
    mountChat();
    await screen.findByTestId('msg-m1');
    expect(mocks.api.listSessionMessages).not.toHaveBeenCalled();

    cleanup();
    vi.clearAllMocks();
    mocks.reviseLatest = true;
    mocks.api.connectWorkbenchEvents.mockReturnValue(() => {});
    mocks.api.onSessionArchived.mockReturnValue(() => {});
    mocks.api.getWorkbenchPrefs.mockResolvedValue({});
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
    mocks.api.probeShowPageAccess.mockResolvedValue({ allowed: true });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([makeMsg('m1', { revision: 1 })]));
    mountChat();
    await screen.findByTestId('msg-m1');
    expect(mocks.api.listSessionMessages).not.toHaveBeenCalled();
  });

  it('re-reads tail on OFF -> ON, adopts revision fields, preserves composer/scroll, skips mark-read, carries held_revision on send, and skips read on ON -> OFF', async () => {
    const heldRes = makeMsg('m_res', {
      created_at: '2026-12-22T07:00:00Z',
      content: { text: 'old v1', quick_replies: ['Old'] },
      read_at: '2026-12-22T07:01:00Z',
    });
    const heldWithdrawn = makeMsg('m_wd', {
      created_at: '2026-12-22T07:00:10Z',
      content: { text: 'to withdraw' },
    });
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([heldRes, heldWithdrawn]));

    const freshRes = makeMsg('m_res', {
      created_at: '2026-12-22T07:00:00Z',
      revision: 2,
      revised_at: '2026-12-22T07:05:00Z',
      seen_revision: 2,
      withdrawn: false,
      content: { text: 'new v2', quick_replies: ['Updated'] },
      read_at: '2026-12-22T07:01:00Z',
    });
    const freshWithdrawn = makeMsg('m_wd', {
      created_at: '2026-12-22T07:00:10Z',
      revision: 3,
      revised_at: '2026-12-22T07:06:00Z',
      withdrawn: true,
      content: { text: '' },
    });
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [freshRes, freshWithdrawn],
      next_before_id: null,
    });

    const view = mountChat();
    await screen.findByTestId('msg-m_res');
    expect(mocks.api.listSessionMessages).not.toHaveBeenCalled();

    // User has typed in composer and scrolled up (not following tail).
    const composerInput = screen.getByTestId('composer-input') as HTMLInputElement;
    act(() => {
      composerInput.value = 'still typing';
      composerInput.dispatchEvent(new Event('input', { bubbles: true }));
    });
    if (mocks.transcriptFollowingTailRef) {
      mocks.transcriptFollowingTailRef.current = false;
    }

    // Flip OFF -> ON in place.
    act(() => {
      view.setReviseLatest(true);
    });

    await waitFor(() => expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(1));
    expect(mocks.api.listSessionMessages).toHaveBeenCalledWith(BOT_SESSION, {
      limit: 50,
      tail: true,
      cache: false,
    });

    await waitFor(() => expect(screen.getByTestId('msg-m_res').textContent).toBe('new v2'));
    const resEl = screen.getByTestId('msg-m_res');
    expect(resEl.getAttribute('data-revision')).toBe('2');
    expect(resEl.getAttribute('data-seen-revision')).toBe('2');
    expect(resEl.getAttribute('data-quick-replies')).toBe(JSON.stringify(['Updated']));
    // Already-seen rewrite (seen_revision === revision): no "rewritten since you last looked" line.
    expect(resEl.getAttribute('data-since-due')).toBe('false');

    const wdEl = screen.getByTestId('msg-m_wd');
    expect(wdEl.getAttribute('data-revision')).toBe('3');
    expect(wdEl.getAttribute('data-withdrawn')).toBe('true');

    // Scroll state and composer stay intact; turnover read does not mark messages read.
    expect(mocks.transcriptFollowingTailRef?.current).toBe(false);
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // Sending right after carries held_revision from the refreshed tail.
    await act(async () => {
      await mocks.composer?.onSend('hello after toggle', []);
    });
    const sendCall = mocks.apiFetch.mock.calls.find(
      ([path, init]) =>
        path === `/api/sessions/${BOT_SESSION}/messages`
        && (init as RequestInit | undefined)?.method === 'POST',
    );
    expect(sendCall).toBeTruthy();
    const sentBody = JSON.parse(String((sendCall![1] as RequestInit).body)) as {
      metadata?: { held_revision?: { message_id: string; revision: number } };
    };
    expect(sentBody.metadata?.held_revision).toEqual({ message_id: 'm_wd', revision: 3 });

    // Flip ON -> OFF: zero extra reads, draws without revision UI immediately.
    act(() => {
      view.setReviseLatest(false);
    });
    expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(1);

    // Flip OFF -> ON again: re-reads tail and picks up a newer revision.
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [
        makeMsg('m_res', {
          created_at: '2026-12-22T07:00:00Z',
          revision: 4,
          revised_at: '2026-12-22T07:09:00Z',
          seen_revision: 4,
          content: { text: 'v4 after re-enable', quick_replies: ['Latest'] },
        }),
        freshWithdrawn,
      ],
      next_before_id: null,
    });
    act(() => {
      view.setReviseLatest(true);
    });
    await waitFor(() => expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByTestId('msg-m_res').textContent).toBe('v4 after re-enable'));
  });

  it('does not fetch tail in a historical window, and reads fresh revision fields when returning to the latest tail', async () => {
    mocks.reviseLatest = false;
    mocks.api.getSessionBootstrap.mockResolvedValue(makeBootstrap([makeMsg('m_tail')]));
    mocks.api.listSessionMessages.mockResolvedValueOnce({
      messages: [makeMsg('m_old', { created_at: '2026-12-21T07:00:00Z' })],
      next_before_id: 'm_older',
      next_after_id: 'm_newer',
    });

    const view = mountChat(`/chat/${BOT_SESSION}?msg=m_old`);
    await screen.findByTestId('msg-m_old');
    const callsBeforeToggle = mocks.api.listSessionMessages.mock.calls.length;

    act(() => {
      view.setReviseLatest(true);
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(mocks.api.listSessionMessages.mock.calls.length).toBe(callsBeforeToggle);
    expect(screen.getByTestId('msg-m_old')).toBeTruthy();

    // Returning to the newest messages fetches the tail fresh (`cache: false`) with revision fields.
    mocks.api.listSessionMessages.mockResolvedValueOnce({
      messages: [
        makeMsg('m_tail', {
          revision: 2,
          revised_at: '2026-12-22T07:05:00Z',
          seen_revision: 2,
          content: { text: 'fresh tail v2', quick_replies: ['Continue'] },
        }),
      ],
      next_before_id: 'm_older',
    });
    await act(async () => {
      await mocks.transcriptOnReloadLatest?.();
    });

    expect(mocks.api.listSessionMessages).toHaveBeenLastCalledWith(BOT_SESSION, {
      limit: 50,
      tail: true,
      cache: false,
    });
    const tailEl = await screen.findByTestId('msg-m_tail');
    expect(tailEl.textContent).toBe('fresh tail v2');
    expect(tailEl.getAttribute('data-revision')).toBe('2');
    expect(tailEl.getAttribute('data-seen-revision')).toBe('2');
    expect(tailEl.getAttribute('data-quick-replies')).toBe(JSON.stringify(['Continue']));
  });
});
