/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';

import type { SessionRuntimeState, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import { chatChromeFromBootstrap, readChatSnapshot } from '../../lib/chatSnapshots';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { beginLocalStoreRead, recordLocalStorePage } from '../../lib/localStore';

// A sent message is on screen the moment it is sent, as the row it will be, and
// the server's row takes its place without a flicker, whichever of the POST
// answer and the stream brings it first (usePendingSends). What can go wrong: the
// message showing twice or not at all, the row remounting at the hand-over, an
// outcome that leaves a row the server never accepted, a pending row leaking into
// the stored snapshot, or one surviving the reader who sent it.

const mocks = vi.hoisted(() => ({
  api: {
    cancelSession: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    getCachedSessionDraft: vi.fn(),
    getSessionDraft: vi.fn(),
    getSession: vi.fn(),
    getSessionActivity: vi.fn(),
    getSessionActivityGroup: vi.fn(),
    getSessionBootstrap: vi.fn(),
    getTurnState: vi.fn(),
    getWorkbenchPrefs: vi.fn(),
    listSessionMessages: vi.fn(),
    listSessionQueue: vi.fn(),
    removeQueuedMessage: vi.fn(),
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
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  composerMounts: 0,
  readerPrincipal: null as string | null,
  sessionActionsWritable: [] as boolean[],
  routePicker: null as null | { onChange: (changes: Record<string, unknown>) => void },
  events: null as null | {
    onConnected: () => void;
    onMessageNew: (message: WorkbenchMessage) => void;
    onMessageUpdated: (message: WorkbenchMessage) => void;
    onQueueUpdated: (data: { session_id: string }) => void;
    onConnected: () => void;
  },
  composer: null as ComposerProps | null,
  // What the composer's handle does when the page gives back an unanswered send.
  restoreUnsent: vi.fn((_unsent: unknown) => true),
  canRestoreUnsent: vi.fn(() => true),
  withdrawUnsent: vi.fn((_unsent: unknown) => true),
  appendText: vi.fn(),
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn() },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // As i18next does with a code nobody has put into words.
    t: (key: string, options?: { defaultValue?: string }) => (key === 'errors.service_unavailable' ? options?.defaultValue ?? key : key),
  }),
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
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities, readerPrincipal: mocks.readerPrincipal }),
}));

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

// The session actions menu lists what the page says is writable.
vi.mock('./useSessionActions', () => ({
  useSessionActions: ({ writable }: { writable: boolean }) => (mocks.sessionActionsWritable.push(writable), {
    actions: writable ? [{ id: 'pin', group: 'organize', label: 'pin', onSelect: () => {} }] : [],
    archiveDialog: null,
    requestArchive: () => {},
    canArchive: false,
  }),
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: () => <button type="button" data-testid="show-page-launch">show page</button>,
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
  const { useImperativeHandle, useState } = await import('react');
  return {
    Composer: (props: ComposerProps & { ref?: React.Ref<unknown> }) => {
      mocks.composer = props;
      useImperativeHandle(props.ref, () => ({
        restoreUnsent: (unsent: unknown) => mocks.restoreUnsent(unsent),
        canRestoreUnsent: () => mocks.canRestoreUnsent(),
        withdrawUnsent: (unsent: unknown) => mocks.withdrawUnsent(unsent),
        appendText: (...args: unknown[]) => mocks.appendText(...args),
      }));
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
          {props.actions}
        </div>
      );
    },
  };
});

import { ChatPage } from './ChatPage';

type Deferred<T> = { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void };
const deferred = <T,>(): Deferred<T> => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};

// An ordinary Session: `ses_<handle>` ids are Bot conversations, which place a send differently.
const SESSION = 'sesa';
const BOT_SESSION = 'ses_main';

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const message = (id: string, text: string, extra: Partial<WorkbenchMessage> = {}): WorkbenchMessage => ({
  id,
  scope_id: null,
  session_id: SESSION,
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text,
  content: {},
  metadata: {},
  created_at: `2026-11-01T08:00:0${id.slice(-1)}Z`,
  updated_at: `2026-11-01T08:00:0${id.slice(-1)}Z`,
  delivered_at: `2026-11-01T08:00:0${id.slice(-1)}Z`,
  read_at: null,
  ...extra,
} as WorkbenchMessage);

const agent = { id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief;

const bootstrap = (messages: WorkbenchMessage[]) => ({
  session: { id: SESSION, title: 'Chat', status: 'active', agent_name: 'vibey', agent_backend: 'vibey' } as WorkbenchSession,
  capabilities: { can_chat: true },
  agents: [agent],
  default_agent_name: 'vibey',
  config: { ui: {} },
  messages,
  next_after_id: null,
  next_before_id: null,
  turn_state: idleTurnState,
  queued: [],
  draft: { text: '', updated_at: null },
});

// The server's row for a send: the Delivery the POST answers with, or the
// Message the stream publishes. Both carry the send's metadata.
const serverRow = (post: Post, id = 'd1', extra: Partial<WorkbenchMessage> = {}) => message(id, post.body.text, {
  type: 'user',
  author: 'user',
  source: 'user',
  metadata: post.body.metadata,
  created_at: '2026-11-01T08:00:09Z',
  ...extra,
});

type Post = { body: { text: string; metadata: Record<string, unknown> }; reply: Deferred<Response> };
let posts: Post[];
let live: Deferred<ReturnType<typeof bootstrap>>;

// Links to the two chats, as the sidebar would offer them.
const ChatLinks = () => {
  const navigate = useNavigate();
  return (
    <>
      <button type="button" onClick={() => navigate(`/chat/${SESSION}`)}>open chat a</button>
      <button type="button" onClick={() => navigate('/chat/sesb')}>open chat b</button>
    </>
  );
};

const mount = (path = `/chat/${SESSION}`) => render(
  <MemoryRouter initialEntries={[path]}>
    <ChatLinks />
    <Routes>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Routes>
  </MemoryRouter>,
);

// Store a conversation as the API layer stores a bootstrap of it, and let this
// document hold it in memory, so the chat paints from it.
const storeChat = async (answer: ReturnType<typeof bootstrap>) => {
  await recordLocalStorePage(
    beginLocalStoreRead(answer.session.id),
    { kind: 'tail' },
    answer,
    answer.session,
    chatChromeFromBootstrap(answer),
  );
  await readChatSnapshot(answer.session.id);
};

const openChat = async (messages: WorkbenchMessage[] = [message('m1', 'earlier answer')]) => {
  mount();
  await act(async () => live.resolve(bootstrap(messages)));
  await screen.findByText(messages[0].text);
};

// Send through the page's composer callback without waiting for the server: the
// row must be on screen when the synchronous part of the send has run.
const send = (text: string) => {
  let result!: Promise<boolean | void>;
  act(() => {
    result = Promise.resolve(mocks.composer!.onSend(text));
  });
  return { post: posts[posts.length - 1], result };
};

const rowsOf = (text: string) => screen.queryAllByText(text).map((node) => node.closest('[data-message-id]'));
// The rows a quick-reply answer draws, apart from the agent message its buttons sit in.
const answerRows = (text: string) => rowsOf(text).filter((row) => row && row.getAttribute('data-message-id') !== 'm1');
const sendingRows = () => document.querySelectorAll('[aria-busy="true"][data-message-id]');
/** As the server tells of a message that it has and that waits. */
const ARRIVED = { seen_at: '2026-11-12T09:00:00.000000Z', seen_waits: true };
/** The messages of the chat that wear the eyes. */
const eyesOn = () => Array.from(document.querySelectorAll('[data-seen-sign]'), (each) => (
  each.closest('[data-own-bubble]')!.querySelector('p, [data-message-text]')?.textContent ?? each.closest('[data-own-bubble]')!.textContent));

beforeEach(() => {
  vi.stubGlobal('CSS', { escape: (value: string) => value });
  for (const name of ['ResizeObserver', 'IntersectionObserver']) {
    vi.stubGlobal(name, class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  }
  live = deferred();
  posts = [];
  mocks.events = null;
  mocks.composer = null;
  vi.clearAllMocks();
  setLocalSnapshotPrincipal('local');
  mocks.readerPrincipal = null;
  mocks.restoreUnsent.mockReset().mockReturnValue(true);
  mocks.canRestoreUnsent.mockReset().mockReturnValue(true);
  mocks.withdrawUnsent.mockReset().mockReturnValue(true);
  mocks.inbox = { unreadBySession: {}, markRead: vi.fn(async () => true) };
  mocks.api.connectWorkbenchEvents.mockImplementation((events) => {
    mocks.events = events;
    return () => {};
  });
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getSession.mockReturnValue(new Promise(() => {}));
  mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
  mocks.api.getSessionActivityGroup.mockResolvedValue({});
  mocks.api.getSessionBootstrap.mockReturnValue(live.promise);
  mocks.api.getTurnState.mockResolvedValue(idleTurnState);
  mocks.api.getWorkbenchPrefs.mockResolvedValue({});
  mocks.api.listSessionMessages.mockReturnValue(new Promise(() => {}));
  mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.probeShowPageAccess.mockReturnValue(new Promise(() => {}));
  mocks.api.reconcileSessionDraftAfterSend.mockResolvedValue(undefined);
  mocks.api.recoverSessionDraftAfterRejectedSend.mockResolvedValue(undefined);
  mocks.api.setSessionDraft.mockResolvedValue({ ok: true });
  mocks.apiFetch.mockImplementation((url: string, init?: RequestInit) => {
    if (init?.method === 'POST' && [SESSION, BOT_SESSION, 'sesb'].some((id) => url === `/api/sessions/${id}/messages`)) {
      const reply = deferred<Response>();
      posts.push({ body: JSON.parse(String(init.body)), reply });
      return reply.promise;
    }
    return new Promise(() => {});
  });
});

const originalScrollIntoView = Element.prototype.scrollIntoView;

afterEach(async () => {
  cleanup();
  Element.prototype.scrollIntoView = originalScrollIntoView;
  vi.unstubAllGlobals();
  window.localStorage.clear();
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

describe('ChatPage optimistic send', () => {
  const storeUnsent = () => window.localStorage.setItem(`avibe.unacknowledged-send.v1.${SESSION}:c-1`, JSON.stringify({
    version: 1, sessionId: SESSION, clientId: 'c-1', principal: 'local', text: 'never answered', attachments: [], sentAt: Date.now(),
  }));
  const unsentKept = () => Object.keys(window.localStorage).filter((key) => key.startsWith('avibe.unacknowledged-send.'));

  it('waits for a busy composer without asking the instance, then gives the send back', async () => {
    // Voice capture owning the draft, say: nothing else in the chat may change
    // once it ends, so the page checks again on its own, and only asks the
    // instance once the composer can take the message.
    storeUnsent();
    mocks.canRestoreUnsent.mockReturnValueOnce(false).mockReturnValueOnce(false);
    mocks.readerPrincipal = 'local';
    // The chat has older history; the send is not in it.
    const reads: unknown[] = [];
    const latest = message('m1', 'earlier answer', { created_at: new Date().toISOString() });
    mocks.api.listSessionMessages.mockImplementation(async (_id: string, params: { tail?: boolean }) => {
      reads.push(params);
      return params.tail
        ? { messages: [latest], next_after_id: null, next_before_id: 'm1' }
        : { messages: [], next_after_id: null, next_before_id: null };
    });
    mount();
    await act(async () => live.resolve({ ...bootstrap([latest]), next_before_id: 'm1' }));

    await waitFor(() => expect(mocks.canRestoreUnsent).toHaveBeenCalledTimes(2), { timeout: 3000 });
    expect(reads).toEqual([]);
    await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1), { timeout: 3000 });
    expect(mocks.restoreUnsent).toHaveBeenLastCalledWith(expect.objectContaining({ text: 'never answered' }));
    expect(reads).toEqual([expect.objectContaining({ tail: true }), expect.objectContaining({ beforeId: 'm1' })]);
    expect(unsentKept()).toEqual([]);
  });

  it('asks the instance again before a refused restore is retried', async () => {
    // Refused once; meanwhile the instance took the original send, which a chat
    // shown on an older stretch would never draw.
    storeUnsent();
    mocks.restoreUnsent.mockReturnValueOnce(false);
    mocks.readerPrincipal = 'local';
    let taken = false;
    const latest = message('m1', 'earlier answer', { created_at: new Date().toISOString() });
    mocks.api.listSessionMessages.mockImplementation(async () => ({
      messages: taken ? [latest, message('m2', 'never answered', { type: 'user', metadata: { client_message_id: 'c-1' } })] : [latest],
      next_after_id: null,
      next_before_id: null,
    }));
    mount();
    await act(async () => live.resolve(bootstrap([latest])));

    await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1));
    taken = true;
    await waitFor(() => expect(unsentKept()).toEqual([]), { timeout: 3000 });
    expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1);
  });

  it('takes a restored send back once the busy composer is free, when the conversation shows it', async () => {
    storeUnsent();
    mocks.readerPrincipal = 'local';
    const latest = message('m1', 'earlier answer', { created_at: new Date().toISOString() });
    mocks.api.listSessionMessages.mockResolvedValue({ messages: [latest], next_after_id: null, next_before_id: null });
    mount();
    await act(async () => live.resolve(bootstrap([latest])));
    await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1));

    // Dictating when the instance's copy arrives: the box is not taken from now.
    mocks.canRestoreUnsent.mockReturnValue(false);
    act(() => mocks.events!.onMessageNew(message('m2', 'never answered', {
      type: 'user', author: 'user', source: 'user', metadata: { client_message_id: 'c-1' },
    })));
    await new Promise((resolve) => setTimeout(resolve, 1200));
    expect(mocks.withdrawUnsent).not.toHaveBeenCalled();
    mocks.canRestoreUnsent.mockReturnValue(true);
    await waitFor(() => expect(mocks.withdrawUnsent).toHaveBeenCalledWith(expect.objectContaining({ text: 'never answered' })), { timeout: 3000 });
  });

  it('keeps a typed send on the device until it is answered, and leaves a spoken one to its voice take', async () => {
    // lib/unacknowledgedSends: a typed message lives only there once the composer
    // empties. A spoken one is kept by its voice take (lib/voiceTakeStore) until
    // it lands; a second copy would come back beside it and could be sent twice.
    await openChat();
    const kept = () => Object.keys(window.localStorage).filter((key) => key.startsWith('avibe.unacknowledged-send.'));

    let spoken!: Promise<boolean | void>;
    act(() => {
      spoken = Promise.resolve(mocks.composer!.onSend('spoken words', [], undefined, { input: 'voice' }));
    });
    expect(posts).toHaveLength(1);
    expect(kept()).toEqual([]);

    const { post, result } = send('typed words');
    expect(kept()).toHaveLength(1);
    await act(async () => {
      post.reply.resolve(new Response(JSON.stringify(serverRow(post, 'd2')), { status: 201 }));
      posts[0].reply.resolve(new Response(JSON.stringify(serverRow(posts[0], 'd1')), { status: 201 }));
      await Promise.all([result, spoken]);
    });
    expect(kept()).toEqual([]);
  });

  it('restores a legacy unacknowledged send carrying boundReply as an ordinary draft and sends it without bound fields', async () => {
    window.localStorage.setItem(`avibe.unacknowledged-send.v1.${SESSION}:c-legacy`, JSON.stringify({
      version: 1,
      sessionId: SESSION,
      clientId: 'c-legacy',
      principal: 'local',
      text: 'legacy bound words',
      attachments: [{
        token: 'tok_legacy',
        name: 'draft.md',
        mime: 'text/markdown',
        size: 120,
        kind: 'file',
        url: '/api/media/tok_legacy',
      }],
      sentAt: Date.now() - 5_000,
      boundReply: {
        sessionId: SESSION,
        messageId: 'm2',
        subject: 'old subject',
        revision: 'c'.repeat(64),
        operationId: 'op-legacy-1',
      },
    }));
    mocks.readerPrincipal = 'local';
    const latest = message('m1', 'earlier answer', { created_at: new Date().toISOString() });
    mocks.api.listSessionMessages.mockResolvedValue({ messages: [latest], next_after_id: null, next_before_id: null });
    mount();
    await act(async () => live.resolve(bootstrap([latest])));

    await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1));
    const restored = mocks.restoreUnsent.mock.calls[0]![0] as Record<string, unknown>;
    expect(restored.text).toBe('legacy bound words');
    expect(restored.attachments).toEqual([expect.objectContaining({ token: 'tok_legacy', name: 'draft.md' })]);
    expect('boundReply' in restored).toBe(false);

    // Resending goes out as an ordinary message with no bound-reply fields or board surface tag.
    const { post, result } = send('legacy bound words');
    expect(post.body.text).toBe('legacy bound words');
    expect('in_reply_to' in post.body).toBe(false);
    expect('operation_id' in post.body).toBe(false);
    expect('revision' in post.body).toBe(false);
    expect(post.body.metadata).not.toHaveProperty('input_surface');
    await act(async () => {
      post.reply.resolve(new Response(JSON.stringify(serverRow(post, 'd-legacy')), { status: 201 }));
      await result;
    });
  });

  it('posts an attachment-only message with empty text and content.attachments', async () => {
    await openChat();
    const file = {
      localId: 'loc-file-1',
      token: 'tok-file-only',
      name: 'release-notes.pdf',
      mime: 'application/pdf',
      size: 2048,
      kind: 'file' as const,
      url: '/api/media/tok-file-only',
      status: 'ready' as const,
    };

    let sendPromise!: Promise<boolean | void>;
    act(() => {
      sendPromise = Promise.resolve(mocks.composer!.onSend('', [file]));
    });

    expect(posts).toHaveLength(1);
    expect(posts[0].body.text).toBe('');
    expect(posts[0].body.content).toEqual({
      text: '',
      attachments: [expect.objectContaining({ token: 'tok-file-only', name: 'release-notes.pdf' })],
    });

    await act(async () => {
      posts[0].reply.resolve(new Response(JSON.stringify(serverRow(posts[0], 'd-file-only')), { status: 201 }));
      await sendPromise;
    });
  });

  it('shows the sent message at once, as sending, before the server answers', async () => {
    await openChat();

    const { post } = send('hello there');

    // No await: the row is in the render the send made.
    expect(rowsOf('hello there')).toHaveLength(1);
    expect(rowsOf('hello there')[0]?.getAttribute('aria-busy')).toBe('true');
    expect(post.body.metadata.client_message_id).toEqual(expect.any(String));
  });

  it('lets the POST answer take the row over in place when it lands first, and ignores the stream copy after', async () => {
    await openChat();
    const { post, result } = send('hello there');
    const bubble = screen.getByText('hello there');

    await act(async () => post.reply.resolve(Response.json(serverRow(post, 'd1', { projection: 'claimed_delivery' }), { status: 201 })));
    await act(async () => result);

    expect(rowsOf('hello there')).toHaveLength(1);
    expect(rowsOf('hello there')[0]?.getAttribute('data-message-id')).toBe('d1');
    expect(sendingRows()).toHaveLength(0);
    // The same element: the server row took the pending row's place, no remount.
    expect(screen.getByText('hello there')).toBe(bubble);

    act(() => mocks.events!.onMessageNew(serverRow(post)));
    expect(rowsOf('hello there')).toHaveLength(1);
  });

  it('lets the stream copy take the row over in place when it lands first, and the POST answer after changes nothing', async () => {
    await openChat();
    const { post, result } = send('hello there');
    const bubble = screen.getByText('hello there');

    act(() => mocks.events!.onMessageNew(serverRow(post)));
    expect(rowsOf('hello there')).toHaveLength(1);
    expect(rowsOf('hello there')[0]?.getAttribute('data-message-id')).toBe('d1');
    expect(sendingRows()).toHaveLength(0);
    expect(screen.getByText('hello there')).toBe(bubble);

    await act(async () => post.reply.resolve(Response.json(serverRow(post), { status: 201 })));
    await act(async () => result);
    expect(rowsOf('hello there')).toHaveLength(1);
  });

  it('withdraws the row when the send was queued, once the queue shows it', async () => {
    await openChat();
    const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
    const { post, result } = send('do this next');
    let answered = false;
    void result.then(() => {
      answered = true;
    });

    await act(async () => post.reply.resolve(Response.json(
      { ...serverRow(post, 'q1', { type: 'queued', state: 'queued' }), queued: true },
      { status: 201 },
    )));
    // The composer is free again, but the queue has not been read yet: the
    // message stays where it is.
    expect(answered).toBe(true);
    await expect(result).resolves.toBeUndefined();
    expect(rowsOf('do this next')).toHaveLength(1);

    await act(async () => queueRead.resolve({ queued: [serverRow(post, 'q1', { type: 'queued', state: 'queued' })] }));
    // Now it is in the queue strip only, not in the transcript.
    await waitFor(() => expect(sendingRows()).toHaveLength(0));
    expect(screen.queryAllByText('do this next')).toHaveLength(1);
    expect(rowsOf('do this next')[0]).toBeNull();
  });

  it('keeps a queued row while the queue cannot be read, until a later read shows it', async () => {
    await openChat();
    mocks.api.listSessionQueue.mockRejectedValueOnce(new Error('offline'));
    const { post, result } = send('do this next');
    const queued = serverRow(post, 'q1', { type: 'queued', state: 'queued' });

    await act(async () => post.reply.resolve(Response.json({ ...queued, queued: true }, { status: 201 })));
    await act(async () => result);
    // The queue read failed: the strip does not have it, so the row stays.
    expect(rowsOf('do this next')).toHaveLength(1);

    mocks.api.listSessionQueue.mockResolvedValue({ queued: [queued] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    await waitFor(() => expect(sendingRows()).toHaveLength(0));
    expect(screen.queryAllByText('do this next')).toHaveLength(1);
    expect(rowsOf('do this next')[0]).toBeNull();
  });

  it('lets the bootstrap of a chat opened again show where a queued send went', async () => {
    await openChat();
    mocks.api.listSessionQueue.mockRejectedValueOnce(new Error('offline'));
    const { post, result } = send('do this next');
    const queued = serverRow(post, 'q1', { type: 'queued', state: 'queued' });
    await act(async () => post.reply.resolve(Response.json({ ...queued, queued: true }, { status: 201 })));
    await act(async () => result);
    expect(rowsOf('do this next')).toHaveLength(1);

    const chatB = bootstrap([message('b1', 'chat b answer', { session_id: 'sesb' })]);
    mocks.api.getSessionBootstrap.mockImplementation((id: string) => Promise.resolve(
      id === SESSION
        ? { ...bootstrap([message('m1', 'earlier answer')]), queued: [queued] }
        : { ...chatB, session: { ...chatB.session, id: 'sesb' } },
    ));
    act(() => screen.getByRole('button', { name: 'open chat b' }).click());
    await screen.findByText('chat b answer');
    act(() => screen.getByRole('button', { name: 'open chat a' }).click());
    await screen.findByText('earlier answer');

    await waitFor(() => expect(sendingRows()).toHaveLength(0));
    expect(screen.queryAllByText('do this next')).toHaveLength(1);
    expect(rowsOf('do this next')[0]).toBeNull();
  });

  it('does not take a queue read begun before the send was queued as showing it', async () => {
    await openChat();
    const earlier = deferred<{ queued: WorkbenchMessage[] }>();
    const later = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValueOnce(earlier.promise).mockReturnValueOnce(later.promise);
    const { post, result } = send('do this next');
    const queued = serverRow(post, 'q1', { type: 'queued', state: 'queued' });
    // Another queue change is being read while the POST is out.
    act(() => mocks.events!.onQueueUpdated({ session_id: SESSION }));

    await act(async () => post.reply.resolve(Response.json({ ...queued, queued: true }, { status: 201 })));
    await act(async () => result);
    await act(async () => earlier.resolve({ queued: [] }));
    expect(rowsOf('do this next')).toHaveLength(1);

    await act(async () => later.resolve({ queued: [queued] }));
    await waitFor(() => expect(sendingRows()).toHaveLength(0));
    expect(screen.queryAllByText('do this next')).toHaveLength(1);
  });

  it('keeps a queued row a turn took before the queue was read, until the transcript shows it', async () => {
    await openChat();
    const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
    const tail = deferred<unknown>();
    mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
    mocks.api.listSessionMessages.mockReturnValue(tail.promise);
    const { post, result } = send('do this next');

    await act(async () => post.reply.resolve(Response.json(
      { ...serverRow(post, 'q1', { type: 'queued', state: 'queued' }), queued: true },
      { status: 201 },
    )));
    await act(async () => result);
    // The turn claimed it already: the queue no longer lists it, and its row is
    // not in the transcript yet.
    await act(async () => queueRead.resolve({ queued: [] }));
    expect(rowsOf('do this next')).toHaveLength(1);
    expect(mocks.api.listSessionMessages).toHaveBeenCalledWith(SESSION, { limit: 50, tail: true, cache: false });

    // The transcript shows it, merged with the input the turn took with it.
    const claimed = message('p1', 'the earlier input, and do this next', {
      type: 'user', author: 'user', source: 'user', projection: 'claimed_delivery', state: 'claimed',
    });
    await act(async () => tail.resolve({ messages: [message('m1', 'earlier answer'), claimed], next_before_id: null }));
    await waitFor(() => expect(sendingRows()).toHaveLength(0));
    expect(rowsOf('do this next')).toHaveLength(0);
    expect(document.querySelector('[data-message-id="p1"]')).not.toBeNull();
  });

  it('does not take a transcript read begun before the queue stopped listing the send as showing it', async () => {
    await openChat();
    const queueAfterSend = deferred<{ queued: WorkbenchMessage[] }>();
    const tailBefore = deferred<unknown>();
    const tailAfter = deferred<unknown>();
    mocks.api.listSessionQueue.mockReturnValueOnce(queueAfterSend.promise).mockReturnValue(new Promise(() => {}));
    mocks.api.listSessionMessages.mockReturnValueOnce(tailBefore.promise).mockReturnValueOnce(tailAfter.promise);
    const { post, result } = send('do this next');
    await act(async () => post.reply.resolve(Response.json(
      { ...serverRow(post, 'q1', { type: 'queued', state: 'queued' }), queued: true },
      { status: 201 },
    )));
    await act(async () => result);
    // A reconnect starts its transcript read before the queue read lands.
    act(() => mocks.events!.onConnected());
    await act(async () => queueAfterSend.resolve({ queued: [] }));

    await act(async () => tailBefore.resolve({ messages: [message('m1', 'earlier answer')], next_before_id: null }));
    expect(rowsOf('do this next')).toHaveLength(1);

    const claimed = message('p1', 'do this next, as the turn took it', {
      type: 'user', author: 'user', source: 'user', projection: 'claimed_delivery', state: 'claimed',
    });
    await act(async () => tailAfter.resolve({ messages: [message('m1', 'earlier answer'), claimed], next_before_id: null }));
    await waitFor(() => expect(sendingRows()).toHaveLength(0));
  });

  it('withdraws the row, keeps the words for later, and shows the archived error when the chat was archived', async () => {
    await openChat();
    const { post, result } = send('one more thing');

    await act(async () => post.reply.resolve(Response.json(
      { error: 'archived', code: 'session_archived' },
      { status: 409 },
    )));

    await expect(result).resolves.toBe(false);
    expect(rowsOf('one more thing')).toHaveLength(0);
    expect(screen.getByText('chat.archived.sendBlocked')).toBeTruthy();
    expect(mocks.api.cacheSessionDraft).toHaveBeenCalledWith(SESSION, 'one more thing');
    expect(mocks.api.convergeSessionArchived).toHaveBeenCalledWith(SESSION);
  });

  it('withdraws the row, shows the error, and gives the draft back when the server refuses the send', async () => {
    await openChat();
    const { post, result } = send('please refuse me');

    await act(async () => post.reply.resolve(Response.json({ error: { code: 'agent_unavailable', message: 'Agent is unavailable' } }, { status: 500 })));

    await expect(result).resolves.toBe(false);
    expect(rowsOf('please refuse me')).toHaveLength(0);
    expect(screen.getByText('errors.agent_unavailable')).toBeTruthy();
    expect(mocks.api.recoverSessionDraftAfterRejectedSend).toHaveBeenCalledWith(SESSION);
  });

  it('withdraws the row, shows the error, and gives the draft back when the network fails', async () => {
    await openChat();
    const { post, result } = send('lost in transit');

    await act(async () => post.reply.reject(new Error('Failed to fetch')));

    await expect(result).resolves.toBe(false);
    expect(rowsOf('lost in transit')).toHaveLength(0);
    expect(screen.getByText('chat.compose.sendFailed')).toBeTruthy();
    expect(screen.queryByText('Failed to fetch')).toBeNull();
    expect(mocks.api.recoverSessionDraftAfterRejectedSend).toHaveBeenCalledWith(SESSION);
  });

  it.each([
    [{ error: 'service_unavailable' }, 'chat.compose.sendFailed'],
    [null, 'chat.compose.sendFailed'],
    [{ state: 'retired', dispatch_error: 'dispatch_failed', detail: { code: 'refused' } }, 'chat.compose.sendFailed'],
    [{ error: 'The attachment is too large.' }, 'errors.The attachment is too large.'],
  ])('says in words why it was not sent, never the name the program has for it: %j', async (body, words) => {
    await openChat();
    const { post, result } = send('while it restarts');
    await act(async () => post.reply.resolve(body ? Response.json(body, { status: 503 }) : new Response('<html>', { status: 502 })));
    await expect(result).resolves.toBe(false);
    expect(document.querySelector('[role="alert"]')?.textContent).toBe(words);
  });

  describe('refused after another message was begun', () => {
    const begunSince = async (refuse: (post: ReturnType<typeof send>['post']) => void) => {
      mocks.readerPrincipal = 'local';
      await openChat();
      const { post, result } = send('the first one');
      mocks.api.getCachedSessionDraft.mockReturnValue('the second one');
      await act(async () => refuse(post));
      await expect(result).resolves.toBe('kept');
      return String((post.body as { metadata: { client_message_id: string } }).metadata.client_message_id);
    };

    it.each([
      ['by the server', (post: ReturnType<typeof send>['post']) => post.reply.resolve(Response.json({ error: 'service_unavailable' }, { status: 503 }))],
      ['by the net', (post: ReturnType<typeof send>['post']) => post.reply.reject(new Error('Failed to fetch'))],
    ])('comes back into the box once the instance says it has it not: %s', async (_name, refuse) => {
      mocks.api.listSessionMessages.mockResolvedValue({ messages: [], next_after_id: null, next_before_id: null });
      await begunSince(refuse);
      await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1), { timeout: 3000 });
      expect(mocks.restoreUnsent).toHaveBeenLastCalledWith(expect.objectContaining({ text: 'the first one' }));
      expect(unsentKept()).toEqual([]);
      // While the instance is away these reads fail again and again: never a toast for each.
      const asked = mocks.api.listSessionMessages.mock.calls.filter(([, params]) => params?.tail && params.cache === false);
      expect(asked.length).toBeGreaterThan(0);
      for (const [, params] of asked) expect(params).toMatchObject({ quiet: true });
      expect(mocks.api.listSessionQueue).toHaveBeenCalledWith(SESSION, { cache: false, quiet: true });
    });

    it('keeps it also when the next one was begun before this page sent the first', async () => {
      mocks.readerPrincipal = 'local';
      mocks.api.listSessionMessages.mockResolvedValue({ messages: [], next_after_id: null, next_before_id: null });
      await openChat();
      mocks.api.getCachedSessionDraft.mockReturnValue('the second one');
      const { post, result } = send('the first one');
      await act(async () => post.reply.reject(new Error('Failed to fetch')));
      await expect(result).resolves.toBe('kept');
      await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1), { timeout: 3000 });
    });

    it('comes back to him when he left the chat and is in it again before the answer', async () => {
      mocks.readerPrincipal = 'local';
      mocks.api.listSessionMessages.mockResolvedValue({ messages: [], next_after_id: null, next_before_id: null });
      await openChat();
      const { post, result } = send('the first one');
      cleanup();
      live = deferred();
      await openChat();
      mocks.api.getCachedSessionDraft.mockReturnValue('the second one');
      await act(async () => post.reply.reject(new Error('Failed to fetch')));
      await expect(result).resolves.toBe('kept');
      await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1), { timeout: 3000 });
    });

    const goAway = {
      'through another chat': async () => {
        fireEvent.click(screen.getByText('open chat b'));
        await waitFor(() => expect(screen.queryByText('earlier answer')).toBeNull());
        live = deferred();
        fireEvent.click(screen.getByText('open chat a'));
        await act(async () => live.resolve(bootstrap([message('m1', 'earlier answer')])));
        await screen.findByText('earlier answer');
      },
      'on a page of its own': async () => {
        cleanup();
        live = deferred();
        await openChat();
      },
    };
    it.each(Object.entries(goAway))('comes back into the empty box of the chat he left and is in again: %s', async (_name, leaveAndReturn) => {
      mocks.readerPrincipal = 'local';
      mocks.api.listSessionMessages.mockResolvedValue({ messages: [], next_after_id: null, next_before_id: null });
      await openChat();
      const { post, result } = send('the first one');
      await leaveAndReturn();
      await act(async () => post.reply.reject(new Error('Failed to fetch')));
      await expect(result).resolves.toBe('kept');
      await waitFor(() => expect(mocks.restoreUnsent).toHaveBeenCalledTimes(1), { timeout: 3000 });
      expect(mocks.restoreUnsent).toHaveBeenLastCalledWith(expect.objectContaining({ text: 'the first one' }));
      expect(unsentKept()).toEqual([]);
    });

    it('goes to the saved draft as before when he has left and is not back', async () => {
      mocks.readerPrincipal = 'local';
      await openChat();
      const { post, result } = send('the first one');
      fireEvent.click(screen.getByText('open chat b'));
      await waitFor(() => expect(screen.queryByText('earlier answer')).toBeNull());
      await act(async () => post.reply.reject(new Error('Failed to fetch')));
      await expect(result).resolves.toBe(false);
      expect(unsentKept()).toEqual([]);
    });

    it('does not come back when the instance has it after all', async () => {
      let clientId = '';
      mocks.api.listSessionMessages.mockImplementation(async () => ({
        messages: [message('m9', 'the first one', { type: 'user', author: 'user', metadata: { client_message_id: clientId } })],
        next_after_id: null,
        next_before_id: null,
      }));
      clientId = await begunSince((post) => {
        clientId = String((post.body as { metadata: { client_message_id: string } }).metadata.client_message_id);
        post.reply.reject(new Error('Failed to fetch'));
      });
      await waitFor(() => expect(unsentKept()).toEqual([]), { timeout: 3000 });
      expect(mocks.restoreUnsent).not.toHaveBeenCalled();
    });
  });

  it('says of a message the server has not answered for a while that it has not arrived, and shows the eyes once it has', async () => {
    await openChat();
    const { post, result } = send('while nobody is there');
    const [row] = rowsOf('while nobody is there');
    expect(row!.getAttribute('aria-busy')).toBe('true');
    expect([eyesOn(), document.querySelector('[data-undelivered]')]).toEqual([[], null]);
    await waitFor(() => expect(document.querySelector('[data-undelivered]')).toBeTruthy(), { timeout: 7_000 });
    const held = serverRow(post, 'd1', { type: null as never, state: 'reserved', ...ARRIVED });
    const read = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(read.promise);
    await act(async () => post.reply.resolve(Response.json({ ...held, queued: true, dispatch_pending: true })));
    await act(async () => result);
    // From the answer itself, before anything else was read.
    expect([eyesOn(), row!.getAttribute('aria-busy'), document.querySelector('[data-undelivered]')]).toEqual([['while nobody is there'], null, null]);
    await act(async () => read.resolve({ queued: [held] }));
    expect(eyesOn()).toEqual(['while nobody is there']);
    expect(rowsOf('while nobody is there')).toEqual([row]);
  }, 12_000);

  it('has the eyes on his last message alone, wherever it waits', async () => {
    await openChat();
    const mine = message('u1', 'first', { type: 'user', author: 'user', source: 'user', seen_at: '2026-11-12T08:00:00.000000Z' });
    act(() => mocks.events!.onMessageNew(mine));
    expect(eyesOn()).toEqual(['first']);
    const queued = message('d1', 'second', { type: 'queued', author: 'user', source: 'user', state: 'queued', ...ARRIVED });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [queued] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    expect([eyesOn(), document.querySelector('[data-queue-row] [data-seen-in-row]') !== null]).toEqual([[], true]);
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    expect(eyesOn()).toEqual(['first']);
  });

  it('keeps a message the server holds until it can hand it over in the chat, and never in the queue', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await openChat();
      const { post, result } = send('while nobody is there');
      const held = serverRow(post, 'd1', { type: null as never, state: 'reserved', ...ARRIVED });
      mocks.api.listSessionQueue.mockResolvedValue({ queued: [held] });
      await act(async () => post.reply.resolve(Response.json({ id: 'd1', delivery_id: 'd1', state: 'reserved', delivery_state: 'reserved', queued: true, dispatch_pending: true })));
      await act(async () => result);
      // Shown once, and as a row of the chat: the queue strip draws none of its own.
      const rows = () => rowsOf('while nobody is there').filter((row) => row !== null);
      expect(screen.getAllByText('while nobody is there')).toHaveLength(1);
      expect(rows()).toHaveLength(1);
      // Nothing works on it yet; advance past the 5s unconfirmed window deterministically.
      expect(mocks.composer!.busy).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(6_000); });
      expect([rows().length, eyesOn(), document.querySelector('[data-undelivered]')]).toEqual([1, ['while nobody is there'], null]);

      // Handed over: the row it becomes takes its place, also before the queue is read again.
      act(() => mocks.events!.onMessageNew(serverRow(post, 'm77')));
      expect(rows()).toHaveLength(1);
      expect(rows()[0]!.getAttribute('data-message-id')).toBe('m77');
      expect(document.querySelector('[data-undelivered]')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  // Owner, 2026-12-30: it queues, and he is not to notice.
  it('keeps a message that met a Turn just ending in the chat, and never in the queue', async () => {
    await openChat();
    const { post, result } = send('one more thing');
    const queued = serverRow(post, 'd1', { type: null as never, state: 'queued', next_turn: true });
    const read = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(read.promise);
    const strip = () => document.querySelector('[data-queue-batch]');
    const inChat = () => rowsOf('one more thing').filter((row) => row !== null);
    // Neither from the answer to the send, nor from the queue read after it.
    await act(async () => post.reply.resolve(Response.json({ ...queued, queued: true }, { status: 202 })));
    await act(async () => result);
    expect([strip(), inChat().length]).toEqual([null, 1]);
    await act(async () => read.resolve({ queued: [queued] }));
    expect([strip(), inChat().length]).toEqual([null, 1]);
    expect(document.querySelector('[data-undelivered]')).toBeNull();

    // The next Turn has begun without it: now it waits, and the queue says so.
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [{ ...queued, next_turn: undefined }] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    expect(strip()?.textContent).toContain('one more thing');
    expect(inChat()).toHaveLength(0);
  });

  // The queue no longer lists it once the Turn has it, and its Message comes only when the Agent has begun.
  it.each(['message', 'read'])('keeps such a message in its place until the chat shows it (%s), also on a page that did not send it', async (by) => {
    await openChat();
    const queued = message('d1', 'one more thing', { type: null as never, author: 'user', source: 'user', state: 'queued', next_turn: true });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [queued] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    const inChat = () => rowsOf('one more thing').filter((row) => row !== null);
    expect(inChat()).toHaveLength(1);
    const place = inChat()[0];

    const tail = deferred<unknown>();
    mocks.api.listSessionMessages.mockReturnValue(tail.promise);
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    expect(inChat()).toEqual([place]);

    const taken = message('d1', 'one more thing', { type: 'user', author: 'user', source: 'user' });
    if (by === 'message') act(() => mocks.events!.onMessageNew(taken));
    else await act(async () => tail.resolve({ messages: [message('m1', 'earlier answer'), taken], next_before_id: null }));
    expect(inChat()).toHaveLength(1);
  });

  it('shows two of them once when the Turn took them as one message, and the read of the chat failed', async () => {
    await openChat();
    const two = ['d1', 'd2'].map((id, index) => message(id, ['first of two', 'second of two'][index], {
      type: null as never, author: 'user', source: 'user', state: 'queued', next_turn: true, metadata: { client_message_id: `c${id}` }, ...(index ? ARRIVED : {}),
    }));
    mocks.api.listSessionQueue.mockResolvedValue({ queued: two });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    mocks.api.listSessionMessages.mockRejectedValue(new Error('Failed to fetch'));
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    // Two reads of the queue land before the page has drawn once.
    await act(async () => {
      mocks.events!.onQueueUpdated({ session_id: SESSION });
      mocks.events!.onQueueUpdated({ session_id: SESSION });
    });
    expect(screen.getAllByText('first of two')).toHaveLength(1);
    expect(screen.getAllByText('second of two')).toHaveLength(1);
    expect(eyesOn()).toEqual(['second of two']);

    act(() => mocks.events!.onMessageNew(message('d1', 'first and second', {
      type: 'user', author: 'user', source: 'user', metadata: { client_message_id: 'cd1', merged_delivery_ids: ['topic:d1', 'topic:d2'] }, ...ARRIVED,
    })));
    expect(eyesOn()).toEqual(['first and second']);
    expect(screen.queryByText('first of two')).toBeNull();
    expect(screen.queryByText('second of two')).toBeNull();
  });

  it('lets such a message go when the chat turns out not to have it', async () => {
    await openChat();
    const queued = message('d1', 'one more thing', { type: null as never, author: 'user', source: 'user', state: 'queued', next_turn: true });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [queued] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    mocks.api.listSessionMessages.mockResolvedValue({ messages: [message('m1', 'earlier answer')], next_before_id: null });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    await waitFor(() => expect(screen.queryByText('one more thing')).toBeNull());
  });

  describe('recalling a message from the queue', () => {
    const words = 'one more thing';
    const queueIs = async (extra: Partial<WorkbenchMessage> = {}) => {
      mocks.api.listSessionQueue.mockResolvedValue({
        queued: [message('d1', words, { type: 'queued', author: 'user', source: 'user', state: 'queued', ...extra } as never)],
      });
      await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    };
    const press = () => act(async () => fireEvent.click(screen.getByRole('button', { name: 'chat.queue.recall' })));

    it('puts it back into the input', async () => {
      await openChat();
      await queueIs();
      mocks.api.removeQueuedMessage.mockResolvedValue({ removed: true });
      await press();
      expect(mocks.api.removeQueuedMessage).toHaveBeenCalledWith(SESSION, 'd1', { recall: true });
      expect(mocks.appendText.mock.calls.map(([text]) => text)).toEqual([words]);
    });

    it('gives nothing back when it was too late', async () => {
      await openChat();
      await queueIs();
      mocks.api.removeQueuedMessage.mockResolvedValue({ removed: false });
      await press();
      expect(mocks.appendText).not.toHaveBeenCalled();
    });

    it('keeps the words in the draft of the chat he has left meanwhile', async () => {
      await openChat();
      await queueIs();
      const answer = deferred<{ removed: boolean }>();
      mocks.api.removeQueuedMessage.mockReturnValue(answer.promise);
      mocks.api.getSessionDraft.mockResolvedValue({ text: 'begun' });
      await press();
      cleanup();
      await act(async () => answer.resolve({ removed: true }));
      expect(mocks.api.setSessionDraft).toHaveBeenLastCalledWith(SESSION, `begun ${words}`);
      expect(mocks.appendText).not.toHaveBeenCalled();
    });

    it('takes nothing back while the input takes no words', async () => {
      await openChat();
      await queueIs();
      mocks.canRestoreUnsent.mockReturnValue(false);
      await press();
      mocks.canRestoreUnsent.mockReturnValue(true);
      expect(mocks.api.removeQueuedMessage).not.toHaveBeenCalled();
    });

    // Owner, 2027-01-01.
    it('is not offered on a message that waits in the chat', async () => {
      await openChat();
      await queueIs({ next_turn: true });
      fireEvent.click(screen.getByText(words));
      expect(screen.queryByRole('button', { name: 'chat.queue.recall' })).toBeNull();
      expect(document.querySelector('[data-message-bar]')).toBeNull();
    });
  });

  it('leaves a Turn alone that started before the answer said that the message waits', async () => {
    await openChat();
    const { post, result } = send('while nobody is there');
    act(() => mocks.events!.onTurnStart({ session_id: SESSION }));
    await act(async () => post.reply.resolve(Response.json({ id: 'd1', state: 'reserved', queued: true, dispatch_pending: true })));
    await act(async () => result);
    expect(mocks.composer!.busy).toBe(true);
  });

  it('keeps a held message where it was sent, above what came after it', async () => {
    await openChat();
    const { post, result } = send('while nobody is there');
    const held = serverRow(post, 'd1', { type: null as never, state: 'reserved' });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [held] });
    await act(async () => post.reply.resolve(Response.json({ id: 'd1', state: 'reserved', queued: true, dispatch_pending: true })));
    await act(async () => result);
    act(() => mocks.events!.onMessageNew(message('m9', 'a late answer', { created_at: new Date(Date.parse(held.created_at) + 60_000).toISOString() })));
    const mine = await screen.findByText('while nobody is there');
    expect(mine.compareDocumentPosition(screen.getByText('a late answer')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('says the same words again as a new message once the server has refused the first for certain', async () => {
    await openChat();
    const first = send('did it arrive?');
    await act(async () => first.post.reply.reject(new Error('Failed to fetch')));
    await act(async () => first.result);
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [serverRow(first.post, 'd1', { type: null as never, state: 'retired', unconfirmed: true, unsent: true })] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    await screen.findByText('chat.queue.unconfirmed.unsent');
    const again = send('did it arrive?');
    expect(again.post.body.metadata.client_message_id).not.toBe(first.post.body.metadata.client_message_id);
  });

  describe('the same words sent again after an answer', () => {
    const sentWith = async (answer: Response | Error, again = 'did it arrive?') => {
      await openChat();
      const first = send('did it arrive?');
      await act(async () => (answer instanceof Error ? first.post.reply.reject(answer) : first.post.reply.resolve(answer)));
      await first.result;
      const second = send(again);
      return [first.post.body.metadata.client_message_id, second.post.body.metadata.client_message_id];
    };
    const answered = (status: number, body: object = {}) => Response.json(body, { status });

    it.each([
      ['an error after which the server may hold them', () => answered(500)],
      ['a message that is held and not yet handed over', () => answered(503, { dispatch_error: 'dispatch_pending' })],
      ['no answer at all', () => new Error('Failed to fetch')],
    ])('are the same message after %s', async (_name, answer) => {
      const [first, second] = await sentWith(answer());
      expect(second).toBe(first);
    });

    it.each([
      ['a message the server has taken back', () => answered(502, { state: 'retired', dispatch_error: 'internal_unavailable' })],
      ['a refusal', () => answered(409, { code: 'bot_unavailable' })],
    ])('are a new message after %s', async (_name, answer) => {
      const [first, second] = await sentWith(answer());
      expect(second).not.toBe(first);
    });

    it('are a new message once the first has been answered', async () => {
      await openChat();
      const first = send('ok');
      await act(async () => first.post.reply.reject(new Error('Failed to fetch')));
      await first.result;
      // It had arrived after all, and the Agent has answered it. Now he says it again.
      act(() => mocks.events!.onMessageNew(serverRow(first.post)));
      act(() => mocks.events!.onMessageNew(message('m9', 'Anything else?', { created_at: '2030-01-01T00:00:00Z' })));
      const second = send('ok');
      expect(second.post.body.metadata.client_message_id).not.toBe(first.post.body.metadata.client_message_id);
    });

    it('are a new message once they were answered in one row with others that had waited', async () => {
      await openChat();
      const first = send('ok');
      await act(async () => first.post.reply.reject(new Error('Failed to fetch')));
      await first.result;
      // The row the Turn took carries the id of the first of them only.
      act(() => mocks.events!.onMessageNew(message('m8', 'look at this\nok', { type: 'user', author: 'user', source: 'user', metadata: { client_message_id: 'c-other' }, created_at: '2030-01-01T00:00:00Z' })));
      act(() => mocks.events!.onMessageNew(message('m9', 'Done.', { created_at: '2030-01-01T00:00:01Z' })));
      const second = send('ok');
      expect(second.post.body.metadata.client_message_id).not.toBe(first.post.body.metadata.client_message_id);
    });

    it('stay the same message when another row only contains them', async () => {
      await openChat();
      const first = send('ok');
      await act(async () => first.post.reply.reject(new Error('Failed to fetch')));
      await first.result;
      act(() => mocks.events!.onMessageNew(message('m8', 'book it', { type: 'user', author: 'user', source: 'user', metadata: { client_message_id: 'c-other' }, created_at: '2030-01-01T00:00:00Z' })));
      act(() => mocks.events!.onMessageNew(message('m9', 'Done.', { created_at: '2030-01-01T00:00:01Z' })));
      const second = send('ok');
      expect(second.post.body.metadata.client_message_id).toBe(first.post.body.metadata.client_message_id);
    });

    it('stay the same message when an older send in another chat fails meanwhile', async () => {
      await openChat();
      const inA = send('from chat a');
      const chatB = bootstrap([message('b1', 'chat b answer', { session_id: 'sesb' })]);
      mocks.api.getSessionBootstrap.mockResolvedValue({ ...chatB, session: { ...chatB.session, id: 'sesb' } });
      act(() => screen.getByRole('button', { name: 'open chat b' }).click());
      await screen.findByText('chat b answer');
      const first = send('ok');
      await act(async () => first.post.reply.reject(new Error('Failed to fetch')));
      await first.result;
      await act(async () => inA.post.reply.reject(new Error('Failed to fetch')));
      await inA.result;
      const second = send('ok');
      expect(second.post.body.metadata.client_message_id).toBe(first.post.body.metadata.client_message_id);
    });

    it('are a new message long after', async () => {
      await openChat();
      const first = send('ok');
      await act(async () => first.post.reply.reject(new Error('Failed to fetch')));
      await first.result;
      const now = Date.now();
      const clock = vi.spyOn(Date, 'now').mockReturnValue(now + 10 * 60_000);
      const second = send('ok');
      clock.mockRestore();
      expect(second.post.body.metadata.client_message_id).not.toBe(first.post.body.metadata.client_message_id);
    });

    it('are a new message once other words were sent, or when they have changed', async () => {
      const [first, second] = await sentWith(answered(500), 'did it arrive? hello?');
      expect(second).not.toBe(first);
    });
  });

  it('locks a quick reply at once and gives it back when the server already had the answer', async () => {
    await openChat([message('m1', 'Pick one', { content: { quick_replies: ['Yes', 'No'] } })]);

    act(() => screen.getByRole('button', { name: 'Yes' }).click());
    // The answer is on screen and the group is inert, before the server answers.
    expect(answerRows('Yes')).toHaveLength(1);
    expect((screen.getByRole('button', { name: 'No' }) as HTMLButtonElement).disabled).toBe(true);
    const [post] = posts;
    expect(post.body.metadata).toEqual({ quick_reply_for: 'm1', client_message_id: expect.any(String) });
    // It quotes the message it stands on from the start. The instance makes that quote itself, so none is sent.
    expect(answerRows('Yes')[0].querySelector('[data-message-quote]')?.textContent).toBe('Pick one');
    expect(post.body).not.toHaveProperty('quote');

    await act(async () => post.reply.resolve(Response.json({ already_answered: true })));

    await waitFor(() => expect((screen.getByRole('button', { name: 'No' }) as HTMLButtonElement).disabled).toBe(false));
    expect(answerRows('Yes')).toHaveLength(0);
  });

  it('withdraws a refused quick reply and gives the buttons back, without touching the draft', async () => {
    await openChat([message('m1', 'Pick one', { content: { quick_replies: ['Yes', 'No'] } })]);

    act(() => screen.getByRole('button', { name: 'No' }).click());
    expect(answerRows('No')).toHaveLength(1);

    await act(async () => posts[0].reply.resolve(Response.json({ error: { code: 'agent_unavailable', message: 'Agent is unavailable' } }, { status: 500 })));

    await waitFor(() => expect((screen.getByRole('button', { name: 'Yes' }) as HTMLButtonElement).disabled).toBe(false));
    expect(answerRows('No')).toHaveLength(0);
    expect(screen.getByText('errors.agent_unavailable')).toBeTruthy();
    expect(mocks.api.recoverSessionDraftAfterRejectedSend).not.toHaveBeenCalled();
  });

  it('brings a send made while scrolled up into view', async () => {
    await openChat();
    // Opening the chat lands at the bottom on a later frame; let it, then scroll up.
    const frames = () => act(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await frames();
    const scroller = screen.getByTestId('chat-transcript');
    Object.defineProperties(scroller, {
      scrollHeight: { value: 10_000, configurable: true },
      clientHeight: { value: 800, configurable: true },
      scrollTop: { value: 4_000, writable: true, configurable: true },
    });
    // The reader scrolled up: only their own scroll leaves the tail.
    fireEvent.wheel(scroller, { deltaY: -400 });
    fireEvent.scroll(scroller);
    await frames();
    expect(scroller.scrollTop).toBe(4_000);

    send('look at this');

    await waitFor(() => expect(scroller.scrollTop).toBe(10_000));
  });

  it('moves a historical window to the live tail at once, and lands the sent row under it', async () => {
    // The jump into the window looks its row up by id and centers it; jsdom has
    // neither CSS.escape nor scrollIntoView.
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    Element.prototype.scrollIntoView = vi.fn();
    const around = deferred<unknown>();
    const tail = deferred<unknown>();
    mocks.api.listSessionMessages.mockImplementation((_id: string, options: { aroundId?: string; tail?: boolean }) => (
      options.aroundId ? around.promise : options.tail ? tail.promise : new Promise(() => {})
    ));
    mount(`/chat/${SESSION}?msg=m1`);
    await act(async () => live.resolve(bootstrap([message('m5', 'latest answer')])));
    await act(async () => around.resolve({ messages: [message('m1', 'old context')], next_after_id: 'm2', next_before_id: null }));
    await screen.findByText('old context');

    const { post, result } = send('a new question');
    expect(rowsOf('a new question')).toHaveLength(1);
    // The live tail is asked for now, not after the server answers.
    expect(mocks.api.listSessionMessages).toHaveBeenCalledWith(SESSION, { limit: 50, tail: true, cache: false });

    // The POST answers first; the tail was read before the message existed.
    await act(async () => post.reply.resolve(Response.json(serverRow(post), { status: 201 })));
    await act(async () => tail.resolve({ messages: [message('m5', 'latest answer')], next_before_id: null }));
    await act(async () => result);

    expect(screen.queryByText('old context')).toBeNull();
    expect(screen.getByText('latest answer')).toBeTruthy();
    expect(rowsOf('a new question')).toHaveLength(1);
    expect(rowsOf('a new question')[0]?.getAttribute('data-message-id')).toBe('d1');
  });

  it('keeps a row sent from the painted chat through the bootstrap, and hands it to the server row once', async () => {
    // Paint from the stored conversation.
    await storeChat(bootstrap([message('m1', 'earlier answer')]));
    mount();
    await screen.findByText('earlier answer');

    const { post, result } = send('sent while painted');
    // The bootstrap was read before the send.
    await act(async () => live.resolve(bootstrap([message('m1', 'earlier answer'), message('m2', 'live answer')])));
    await screen.findByText('live answer');
    expect(rowsOf('sent while painted')).toHaveLength(1);

    await act(async () => post.reply.resolve(Response.json(serverRow(post), { status: 201 })));
    await act(async () => result);
    expect(rowsOf('sent while painted')).toHaveLength(1);
    expect(sendingRows()).toHaveLength(0);
  });

  it('keeps a pending row with the chat it was sent in', async () => {
    await openChat();
    send('for chat a');
    const chatB = bootstrap([message('b1', 'chat b answer', { session_id: 'sesb' })]);
    mocks.api.getSessionBootstrap.mockImplementation((id: string) => Promise.resolve(
      id === SESSION ? bootstrap([message('m1', 'earlier answer')]) : { ...chatB, session: { ...chatB.session, id: 'sesb' } },
    ));

    act(() => screen.getByRole('button', { name: 'open chat b' }).click());
    await screen.findByText('chat b answer');
    expect(rowsOf('for chat a')).toHaveLength(0);

    // Back while the POST is still out: the row is still on its way.
    act(() => screen.getByRole('button', { name: 'open chat a' }).click());
    await screen.findByText('earlier answer');
    expect(rowsOf('for chat a')).toHaveLength(1);
  });

  it('drops a pending row when another reader is named', async () => {
    await openChat();
    send('from the last reader');
    expect(rowsOf('from the last reader')).toHaveLength(1);

    act(() => setLocalSnapshotPrincipal('someone-else'));
    expect(rowsOf('from the last reader')).toHaveLength(0);
  });

  it('keeps a row sent before the reader was named for the reader named next', async () => {
    setLocalSnapshotPrincipal(null);
    await openChat();
    send('sent on a cold start');

    act(() => setLocalSnapshotPrincipal('local'));
    expect(rowsOf('sent on a cold start')).toHaveLength(1);
  });

  it('drops a pending row when the store is cleared', async () => {
    await openChat();
    send('before sign-out');

    await act(async () => clearLocalSnapshots());
    expect(rowsOf('before sign-out')).toHaveLength(0);
  });
});

describe('ChatPage send while the agent is busy', () => {
  const running: SessionRuntimeState = { ...idleTurnState, in_flight: true, foreground: 'running', native_turn_started: true };

  const openBusyChat = async (messages: WorkbenchMessage[] = [message('m1', 'earlier answer')]) => {
    mocks.api.getTurnState.mockResolvedValue(running);
    mount();
    await act(async () => live.resolve({ ...bootstrap(messages), turn_state: running }));
    await screen.findByText(messages[0].text);
  };

  const queueRowsOf = (text: string) => screen.queryAllByText(text)
    .map((node) => node.closest('[data-queue-row]'))
    .filter((row): row is HTMLElement => row !== null);
  const transcriptRowsOf = (text: string) => rowsOf(text).filter((row) => row !== null);
  const queuedAnswer = (post: Post) => ({ ...serverRow(post, 'q1', { type: 'queued', state: 'queued' }), queued: true });

  it('puts a message sent while a turn runs straight into the queue, as sending', async () => {
    await openBusyChat();

    send('do this next');

    // No await: the row is in the queue strip in the render the send made, and
    // never in the transcript.
    expect(queueRowsOf('do this next')).toHaveLength(1);
    expect(queueRowsOf('do this next')[0].getAttribute('aria-busy')).toBe('true');
    expect(transcriptRowsOf('do this next')).toHaveLength(0);
    // Nothing of it is the server's yet: no removing it, no sending it now.
    const remove = screen.getByRole('button', { name: /^(chat\.queue\.remove|bots\.conversation\.cancelSend)$/ });
    expect((remove as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'chat.queue.sendNow' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('replaces it in place with the server queue row when the POST answers queued', async () => {
    await openBusyChat();
    const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
    const { post, result } = send('do this next');
    const row = queueRowsOf('do this next')[0];

    expect(row.className).toContain('opacity-60');
    await act(async () => post.reply.resolve(Response.json({ ...queuedAnswer(post), ...ARRIVED }, { status: 201 })));
    await act(async () => result);
    expect(queueRowsOf('do this next')).toEqual([row]);
    // The server has it: pale no more, and the eyes stand, before the queue was read.
    expect([row.className.includes('opacity-60'), row.querySelector('[data-seen-in-row]') !== null]).toEqual([false, true]);

    await act(async () => queueRead.resolve({ queued: [serverRow(post, 'q1', { type: 'queued', state: 'queued', ...ARRIVED })] }));
    // The same element, now the server's row: no remount, no reorder, one row.
    expect(queueRowsOf('do this next')).toEqual([row]);
    expect(row.getAttribute('aria-busy')).toBe('false');
    expect(transcriptRowsOf('do this next')).toHaveLength(0);
  });

  it('shows one row when a queue read lists the send before the POST answers', async () => {
    await openBusyChat();
    const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
    const { post } = send('do this next');

    // queue.updated reached this tab before the POST answer did.
    act(() => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    await act(async () => queueRead.resolve({ queued: [serverRow(post, 'q1', { type: 'queued', state: 'queued' })] }));

    expect(queueRowsOf('do this next')).toHaveLength(1);
    expect(queueRowsOf('do this next')[0].getAttribute('aria-busy')).toBe('false');
  });

  it('moves it into the transcript when the server started a turn after all, answer first', async () => {
    await openBusyChat();
    const { post, result } = send('do this next');

    // The turn ended as the message left: the server started a new one with it.
    await act(async () => post.reply.resolve(Response.json(serverRow(post), { status: 201 })));
    await act(async () => result);

    expect(queueRowsOf('do this next')).toHaveLength(0);
    expect(transcriptRowsOf('do this next')).toHaveLength(1);
    expect(transcriptRowsOf('do this next')[0].getAttribute('data-message-id')).toBe('d1');
  });

  it('drops a queued row from the strip once a turn has taken it into the transcript, before the queue is read again', async () => {
    await openBusyChat();
    const { post, result } = send('do this next');
    const queued = serverRow(post, 'q1', { type: 'queued', state: 'queued' });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [queued] });
    await act(async () => post.reply.resolve(Response.json({ ...queued, queued: true }, { status: 201 })));
    await act(async () => result);
    expect(queueRowsOf('do this next')).toHaveLength(1);

    // The turn took it: its Message arrives while the strip still holds the old read.
    mocks.api.listSessionQueue.mockReturnValue(new Promise(() => {}));
    act(() => mocks.events!.onMessageNew(serverRow(post, 'q1')));
    expect(queueRowsOf('do this next')).toHaveLength(0);
    expect(transcriptRowsOf('do this next')).toHaveLength(1);
  });

  it('moves it into the transcript when the server started a turn after all, stream first', async () => {
    await openBusyChat();
    const { post } = send('do this next');

    act(() => mocks.events!.onMessageNew(serverRow(post)));

    // Out of the queue and into the transcript in the same render: one row.
    expect(queueRowsOf('do this next')).toHaveLength(0);
    expect(transcriptRowsOf('do this next')).toHaveLength(1);
  });

  it('withdraws it from the queue and gives the draft back when the server refuses it', async () => {
    await openBusyChat();
    const { post, result } = send('please refuse me');

    await act(async () => post.reply.resolve(Response.json(
      { error: { code: 'agent_unavailable', message: 'Agent is unavailable' } },
      { status: 500 },
    )));

    await expect(result).resolves.toBe(false);
    expect(queueRowsOf('please refuse me')).toHaveLength(0);
    expect(transcriptRowsOf('please refuse me')).toHaveLength(0);
    expect(screen.getByText('errors.agent_unavailable')).toBeTruthy();
    expect(mocks.api.recoverSessionDraftAfterRejectedSend).toHaveBeenCalledWith(SESSION);
  });

  it('follows the transcript to a message drawn in the queue that started a turn after all', async () => {
    await openBusyChat();
    const frames = () => act(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await frames();
    const scroller = screen.getByTestId('chat-transcript');
    Object.defineProperties(scroller, {
      scrollHeight: { value: 10_000, configurable: true },
      clientHeight: { value: 800, configurable: true },
      scrollTop: { value: 4_000, writable: true, configurable: true },
    });
    // The reader scrolled up: only their own scroll leaves the tail.
    fireEvent.wheel(scroller, { deltaY: -400 });
    fireEvent.scroll(scroller);
    const { post, result } = send('do this next');
    await frames();
    // Into the queue: the transcript stays where the reader is.
    expect(scroller.scrollTop).toBe(4_000);

    await act(async () => post.reply.resolve(Response.json(serverRow(post), { status: 201 })));
    await act(async () => result);
    await waitFor(() => expect(scroller.scrollTop).toBe(10_000));
  });

  it('leaves a historical window where it is when the message goes to the queue', async () => {
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    Element.prototype.scrollIntoView = vi.fn();
    mocks.api.getTurnState.mockResolvedValue(running);
    const around = deferred<unknown>();
    mocks.api.listSessionMessages.mockImplementation((_id: string, options: { aroundId?: string }) => (
      options.aroundId ? around.promise : new Promise(() => {})
    ));
    mount(`/chat/${SESSION}?msg=m1`);
    await act(async () => live.resolve({ ...bootstrap([message('m5', 'latest answer')]), turn_state: running }));
    await act(async () => around.resolve({ messages: [message('m1', 'old context')], next_after_id: 'm2', next_before_id: null }));
    await screen.findByText('old context');

    send('do this next');

    expect(queueRowsOf('do this next')).toHaveLength(1);
    expect(mocks.api.listSessionMessages).not.toHaveBeenCalledWith(SESSION, { limit: 50, tail: true, cache: false });
    expect(screen.getByText('old context')).toBeTruthy();
  });

  it('sends to the transcript as before when no turn runs', async () => {
    await openChat();

    send('hello there');

    expect(transcriptRowsOf('hello there')).toHaveLength(1);
    expect(queueRowsOf('hello there')).toHaveLength(0);
  });

  it('keeps a quick reply under the question it answers, even while a turn runs', async () => {
    await openBusyChat([message('m1', 'Pick one', { content: { quick_replies: ['Yes', 'No'] } })]);

    act(() => screen.getByRole('button', { name: 'Yes' }).click());

    expect(answerRows('Yes')).toHaveLength(1);
    expect(queueRowsOf('Yes')).toHaveLength(0);
  });

  // Owner, 2026-11-12: a message must appear once, in its final place. While only the list's seed
  // says a turn runs, the page cannot know where the send goes, so the row waits beside the composer
  // and the server's answer draws it, once, where it went.
  const seededChat = async () => {
    const snapshotSession = { id: SESSION, title: 'Chat', status: 'active', agent_name: 'vibey', agent_backend: 'vibey', agent_status: 'running' } as WorkbenchSession;
    await storeChat({ ...bootstrap([message('m1', 'cached answer')]), session: snapshotSession });
    mount();
    await screen.findByText('cached answer');
  };
  const sendingLineOf = (text: string) => screen.queryAllByText(text).filter((node) => node.closest('[role="status"]'));

  it('holds a send made before the turn state is known beside the composer, then queues it once', async () => {
    await seededChat();
    const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
    const { post, result } = send('sent while painted');

    expect(sendingLineOf('sent while painted')).toHaveLength(1);
    expect(transcriptRowsOf('sent while painted')).toHaveLength(0);
    expect(queueRowsOf('sent while painted')).toHaveLength(0);

    await act(async () => post.reply.resolve(Response.json(queuedAnswer(post), { status: 201 })));
    await act(async () => result);
    expect(sendingLineOf('sent while painted')).toHaveLength(0);
    expect(queueRowsOf('sent while painted')).toHaveLength(1);
    expect(transcriptRowsOf('sent while painted')).toHaveLength(0);
  });

  it('holds a send made before the turn state is known, then draws it once in the transcript when it started a turn', async () => {
    await seededChat();
    const { post, result } = send('sent while painted');
    expect(transcriptRowsOf('sent while painted')).toHaveLength(0);

    await act(async () => post.reply.resolve(Response.json(serverRow(post), { status: 201 })));
    await act(async () => result);
    expect(sendingLineOf('sent while painted')).toHaveLength(0);
    expect(queueRowsOf('sent while painted')).toHaveLength(0);
    expect(transcriptRowsOf('sent while painted')).toHaveLength(1);
  });

  it('keeps the user words in the transcript when a 202 POST answer lacks message text and hands over to the durable row', async () => {
    await seededChat();
    const tailRead = deferred<{ messages: WorkbenchMessage[]; next_after_id: string | null }>();
    mocks.api.listSessionMessages.mockReturnValue(tailRead.promise);

    const { post, result } = send('sent before empty 202');
    expect(sendingLineOf('sent before empty 202')).toHaveLength(1);

    // Server raced acceptance: 202 payload carries the real id with wiped snapshot fields.
    await act(async () => post.reply.resolve(Response.json({
      id: 'd1',
      delivery_id: 'd1',
      state: 'accepted',
      delivery_state: 'claimed',
      queued: false,
      type: null,
      author: null,
      text: '',
    }, { status: 202 })));
    await act(async () => result);

    // The pending send moves into the transcript with the user's words — never an empty bubble.
    expect(sendingLineOf('sent before empty 202')).toHaveLength(0);
    expect(transcriptRowsOf('sent before empty 202')).toHaveLength(1);
    expect(document.querySelector('[data-message-id="d1"]')).toBeNull();

    // Failure notice arrives before the user row is materialized over the tail read.
    act(() => mocks.events!.onMessageNew(message('n1', 'SMOKE_CONTROLLED_AGENT_ERROR', {
      type: 'notify',
      author: 'agent',
      source: 'agent',
      created_at: '2026-11-01T08:00:08Z',
    })));
    expect(transcriptRowsOf('sent before empty 202')).toHaveLength(1);

    // Reconcile brings the durable row with the real id and exact user text.
    const durable = serverRow(post, 'd1');
    await act(async () => tailRead.resolve({
      messages: [message('m1', 'cached answer'), durable],
      next_after_id: null,
    }));
    expect(transcriptRowsOf('sent before empty 202')).toHaveLength(1);
    expect(transcriptRowsOf('sent before empty 202')[0]?.getAttribute('data-message-id')).toBe('d1');
    expect(transcriptRowsOf('sent before empty 202')[0]?.getAttribute('aria-busy')).toBeNull();
  });

  // Its answer shows the send alone. The Turn took it with the one before it, as one message.
  it.each(['stream', 'read'])('does not take a claimed answer for the message it becomes (%s)', async (by) => {
    await seededChat();
    const tail = deferred<{ messages: WorkbenchMessage[]; next_after_id: string | null }>();
    mocks.api.listSessionMessages.mockReturnValue(tail.promise);
    const { post, result } = send('second of two');
    await act(async () => post.reply.resolve(Response.json(serverRow(post, 'd2', { state: 'claimed', queued: false } as never), { status: 202 })));
    await act(async () => result);
    expect(transcriptRowsOf('second of two')).toHaveLength(1);
    expect(document.querySelector('[data-queue-batch]')).toBeNull();

    const merged = message('d1', 'first and second', {
      type: 'user', author: 'user', source: 'user', metadata: { client_message_id: 'c1', merged_delivery_ids: ['d1', 'd2'] },
    });
    if (by === 'stream') act(() => mocks.events!.onMessageNew(merged));
    await act(async () => tail.resolve({ messages: [message('m1', 'cached answer'), merged], next_after_id: null }));
    expect(screen.getAllByText('first and second')).toHaveLength(1);
    expect(screen.queryByText('second of two')).toBeNull();
  });

  it('never replaces an already-streamed user row with an empty 202 POST answer', async () => {
    await seededChat();
    const tailRead = deferred<{ messages: WorkbenchMessage[]; next_after_id: string | null }>();
    mocks.api.listSessionMessages.mockReturnValue(tailRead.promise);

    const { post, result } = send('streamed before empty 202');
    const durable = serverRow(post, 'd1');
    act(() => mocks.events!.onMessageNew(durable));
    expect(transcriptRowsOf('streamed before empty 202')).toHaveLength(1);
    expect(transcriptRowsOf('streamed before empty 202')[0]?.getAttribute('data-message-id')).toBe('d1');

    await act(async () => post.reply.resolve(Response.json({
      id: 'd1',
      delivery_id: 'd1',
      state: 'accepted',
      delivery_state: 'claimed',
      queued: false,
      type: null,
      author: null,
      text: '',
    }, { status: 202 })));
    await act(async () => result);

    expect(transcriptRowsOf('streamed before empty 202')).toHaveLength(1);
    expect(transcriptRowsOf('streamed before empty 202')[0]?.getAttribute('data-message-id')).toBe('d1');
    expect(transcriptRowsOf('streamed before empty 202')[0]?.getAttribute('aria-busy')).toBeNull();

    await act(async () => tailRead.resolve({
      messages: [message('m1', 'cached answer'), durable],
      next_after_id: null,
    }));
    expect(transcriptRowsOf('streamed before empty 202')).toHaveLength(1);
  });
});

describe('ChatPage send in an ordinary Session with the steer setting', () => {
  const running: SessionRuntimeState = { ...idleTurnState, in_flight: true, foreground: 'running', native_turn_started: true };
  const openBusy = async (steer: boolean) => {
    mocks.api.getTurnState.mockResolvedValue(running);
    mount();
    const answer = bootstrap([message('m1', 'earlier answer')]);
    await act(async () => live.resolve({ ...answer, config: { ui: { steer_session_messages: steer } }, turn_state: running }));
    await screen.findByText('earlier answer');
  };
  const queueRowsOf = (text: string) => screen.queryAllByText(text)
    .map((node) => node.closest('[data-queue-row]'))
    .filter((row): row is HTMLElement => row !== null);

  it.each([
    [true, 'chat.compose.placeholderBusySteer', true],
    [false, undefined, false],
  ])('tells the reader what a message sent while the Session works does, with the setting %s', async (steer, placeholder, sendsNow) => {
    await openBusy(steer);

    expect(mocks.composer!.busyPlaceholder).toBe(placeholder);
    expect(mocks.composer!.busySendsNow).toBe(sendsNow);
  });

  it('draws a message sent while the Session works in the transcript while it is steered in, never in the queue strip', async () => {
    await openBusy(true);
    const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
    mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
    const { post, result } = send('also check the tests');
    const row = rowsOf('also check the tests')[0];
    expect(row).toBeTruthy();
    expect(queueRowsOf('also check the tests')).toHaveLength(0);

    const steering = serverRow(post, 'q1', { type: 'queued', state: 'pending_steer', ...ARRIVED });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [steering] });
    await act(async () => post.reply.resolve(Response.json({ ...steering, queued: true }, { status: 201 })));
    await act(async () => result);
    await act(async () => queueRead.resolve({ queued: [steering] }));
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    expect(rowsOf('also check the tests')).toEqual([row]);
    expect([row!.getAttribute('aria-busy'), eyesOn()]).toEqual([null, ['also check the tests']]);
    expect(queueRowsOf('also check the tests')).toHaveLength(0);
  });

  it('moves a message the Turn refused into the queue strip, where it waits as queued', async () => {
    await openBusy(true);
    const { post, result } = send('also check the tests');
    const refused = serverRow(post, 'q1', { type: 'queued', state: 'queued' });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [refused] });
    await act(async () => post.reply.resolve(Response.json({ ...refused, queued: true }, { status: 202 })));
    await act(async () => result);
    await act(async () => mocks.events!.onQueueUpdated({ session_id: SESSION }));
    expect(queueRowsOf('also check the tests')).toHaveLength(1);
    expect(screen.getByText('chat.queue.title')).toBeTruthy();
  });

  it('keeps today\'s queue with the setting off: the sent message goes straight to the strip', async () => {
    await openBusy(false);
    send('also check the tests');

    expect(queueRowsOf('also check the tests')).toHaveLength(1);
    expect(rowsOf('also check the tests').filter((row) => row && !row.closest('[data-queue-row]'))).toHaveLength(0);
  });
});

describe("ChatPage send in a Bot's conversation", () => {
  const running: SessionRuntimeState = { ...idleTurnState, in_flight: true, foreground: 'running', native_turn_started: true };
  const openBusyBot = async () => {
    mocks.api.getTurnState.mockResolvedValue(running);
    mount(`/chat/${BOT_SESSION}`);
    const answer = bootstrap([message('m1', 'earlier answer', { session_id: BOT_SESSION })]);
    await act(async () => live.resolve({ ...answer, session: { ...answer.session, id: BOT_SESSION }, turn_state: running }));
    await screen.findByText('earlier answer');
  };
  const queueRowsOf = (text: string) => screen.queryAllByText(text)
    .map((node) => node.closest('[data-queue-row]'))
    .filter((row): row is HTMLElement => row !== null);
  const transcriptRowsOf = (text: string) => rowsOf(text).filter((row) => row !== null);

  // The user's message is P1 there: a working Bot takes it into its Turn. It goes to the transcript
  // at once, and the queue row the server holds while steering it is drawn there too, not in the strip.
  it.each(['answer first', 'queue read first'] as const)(
    'draws a message sent while the Bot works in the transcript, through the steer, never in the queue strip (%s)',
    async (order) => {
      await openBusyBot();
      const queueRead = deferred<{ queued: WorkbenchMessage[] }>();
      mocks.api.listSessionQueue.mockReturnValue(queueRead.promise);
      const { post, result } = send('also check the tests');
      const row = transcriptRowsOf('also check the tests')[0];
      expect(row).toBeTruthy();
      expect(queueRowsOf('also check the tests')).toHaveLength(0);

      // The server answers a steer as queued (core/internal_server.py), in a steering state.
      const steering = serverRow(post, 'q1', { type: 'queued', state: 'pending_steer', session_id: BOT_SESSION, ...ARRIVED });
      const answer = async () => {
        await act(async () => post.reply.resolve(Response.json({ ...steering, queued: true }, { status: 201 })));
        await act(async () => result);
      };
      const read = async () => {
        await act(async () => queueRead.resolve({ queued: [steering] }));
        await act(async () => mocks.events!.onQueueUpdated({ session_id: BOT_SESSION }));
      };
      mocks.api.listSessionQueue.mockResolvedValue({ queued: [steering] });
      if (order === 'answer first') { await answer(); await read(); } else { await read(); await answer(); }
      expect(transcriptRowsOf('also check the tests')).toEqual([row]);
      expect([row.getAttribute('aria-busy'), eyesOn()]).toEqual([null, ['also check the tests']]);
      expect(queueRowsOf('also check the tests')).toHaveLength(0);
      // What the partner says meanwhile stands below it, and does not move it.
      act(() => mocks.events!.onMessageNew(message('m2', 'about something else', { session_id: BOT_SESSION, created_at: '2099-01-01T00:00:00Z' })));
      expect(row.compareDocumentPosition(screen.getByText('about something else'))).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
      expect(eyesOn()).toEqual(['also check the tests']);

      // The Turn took it: its Message keeps the Delivery's id.
      act(() => mocks.events!.onMessageNew(serverRow(post, 'q1', { session_id: BOT_SESSION })));
      mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
      await act(async () => mocks.events!.onQueueUpdated({ session_id: BOT_SESSION }));
      expect(transcriptRowsOf('also check the tests')).toHaveLength(1);
      expect(queueRowsOf('also check the tests')).toHaveLength(0);
    },
  );

  it('keeps a steer whose receipt is unknown out of the transcript, as a sending row above the composer', async () => {
    await openBusyBot();
    const { post } = send('also check the tests');
    const reconciling = serverRow(post, 'q1', { type: 'queued', state: 'reconciling_steer', session_id: BOT_SESSION });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [reconciling] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: BOT_SESSION }));
    expect(queueRowsOf('also check the tests')).toHaveLength(0);
    expect(transcriptRowsOf('also check the tests')).toHaveLength(0);
    expect(screen.getByText('also check the tests').closest('[data-unconfirmed-row="sending"]')).not.toBeNull();
    expect(screen.getByText('chat.pendingSend.sending')).toBeTruthy();
  });

  it('keeps Send now off while the queue head is a steer drawn in the transcript', async () => {
    await openBusyBot();
    const { post } = send('also check the tests');
    const steering = serverRow(post, 'q1', { type: 'queued', state: 'steering', session_id: BOT_SESSION });
    const harness = message('q2', 'a later note', { type: 'queued', state: 'queued', author: 'user', source: 'user', session_id: BOT_SESSION });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [steering, harness] });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: BOT_SESSION }));
    expect(queueRowsOf('a later note')).toHaveLength(1);
    // The strip reads the real head: it is fenced, so there is nothing Send now could do.
    const sendNow = screen.getByRole('button', { name: /chat\.queue\.(sendNow|sendingNow)/ }) as HTMLButtonElement;
    expect(sendNow.disabled).toBe(true);
  });

});
