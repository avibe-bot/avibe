/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { SessionRuntimeState, VibeAgentBrief, WorkbenchSession } from '../../context/ApiContext';
import { ApiProvider } from '../../context/ApiContext';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { AT_HAND } from '../../lib/atHand';
import { sessionDraftQuotes } from '../../lib/sessionDraftQuotes';
import { passages } from '../../lib/passages';
import { UNACKNOWLEDGED_SEND_PREFIX } from '../../lib/unacknowledgedSends';
import type { ComposerProps } from './Composer';

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  composer: null as ComposerProps | null,
  boxText: 'typed so far',
  showToast: vi.fn(),
  withdrawUnsent: vi.fn((..._unsent: unknown[]) => true),
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn() },
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast: mocks.showToast }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities, readerPrincipal: 'remote:user-a' }),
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
        restoreUnsent: () => true,
        canRestoreUnsent: () => true,
        withdrawUnsent: (...args: unknown[]) => mocks.withdrawUnsent(...args),
        readText: () => mocks.boxText,
        focusInput: () => undefined,
        insertText: (text: string) => {
          const before = mocks.boxText;
          mocks.boxText += text;
          props.onDraftChange?.(mocks.boxText);
          return { before, after: '' };
        },
        appendText: (text: string) => {
          mocks.boxText += text;
          props.onDraftChange?.(mocks.boxText);
        },
      }));
      return <div data-testid="composer">{props.above}</div>;
    },
  };
});

import { ChatPage } from './ChatPage';

const SESSION = 'sesa';

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const agent = { id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief;

const bootstrapPayload = () => ({
  session: { id: SESSION, title: 'Chat', status: 'active', agent_name: 'vibey', agent_backend: 'vibey' } as WorkbenchSession,
  capabilities: { can_chat: true },
  agents: [agent],
  default_agent_name: 'vibey',
  config: { ui: {} },
  messages: [],
  next_after_id: null,
  next_before_id: null,
  turn_state: idleTurnState,
  queued: [],
  draft: { text: '', updated_at: null },
});

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  readyState = MockWebSocket.OPEN;
  send = vi.fn();
  close = vi.fn(() => {
    this.readyState = MockWebSocket.CLOSED;
  });
  addEventListener = vi.fn();
  removeEventListener = vi.fn();
}

class MockEventSource {
  addEventListener = vi.fn();
  removeEventListener = vi.fn();
  close = vi.fn();
}

class MockResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((next) => {
    resolve = next;
  });
  return { promise, resolve };
};

beforeEach(async () => {
  window.localStorage.clear();
  await clearLocalSnapshots();
  setLocalSnapshotPrincipal('remote:user-a');
  mocks.apiFetch.mockReset();
  mocks.composer = null;
  mocks.withdrawUnsent.mockClear();
  mocks.boxText = 'typed so far';
  sessionDraftQuotes.discardAll();
  passages.discardAll();
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: 'visible',
  });
  vi.stubGlobal('WebSocket', MockWebSocket);
  vi.stubGlobal('EventSource', MockEventSource);
  vi.stubGlobal('ResizeObserver', MockResizeObserver);
});

afterEach(async () => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  await clearLocalSnapshots();
});

const mountChat = async () => {
  const view = render(
    <ApiProvider>
      <MemoryRouter initialEntries={[`/chat/${SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>
    </ApiProvider>,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(mocks.composer).not.toBeNull();
  return view;
};

describe('ChatPage post-send draft persistence', () => {
  it('does not PUT a redundant empty draft when the 600 ms autosave fires or the chat unmounts after an accepted send', async () => {
    vi.useFakeTimers();
    const draftPuts: Array<{ text: string; expected_updated_at: string | null }> = [];
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path.includes(`/api/sessions/${SESSION}/bootstrap`)) {
        return Response.json(bootstrapPayload());
      }
      if (path === `/api/sessions/${SESSION}/messages` && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as { text: string };
        return Response.json({
          id: 'msg-1',
          session_id: SESSION,
          platform: 'avibe',
          author: 'user',
          type: 'user',
          source: 'user',
          text: body.text,
          content: {},
          metadata: {},
          created_at: '2026-12-03T01:00:00Z',
          updated_at: '2026-12-03T01:00:00Z',
          delivered_at: '2026-12-03T01:00:00Z',
          read_at: null,
          draft_advanced: true,
          draft: { text: '', updated_at: 'rev-clear-1' },
        }, { status: 202 });
      }
      if (path === `/api/sessions/${SESSION}/draft` && method === 'PUT') {
        const body = JSON.parse(String(init?.body)) as { text: string; expected_updated_at: string | null };
        draftPuts.push(body);
        return Response.json({
          ok: true,
          draft: { text: body.text, updated_at: `rev-put-${draftPuts.length}` },
        });
      }
      if (path.includes('/turn-state')) return Response.json(idleTurnState);
      if (path.includes('/queue')) return Response.json({ queued: [] });
      if (path.includes('/activity')) return Response.json({ items: [], running: false });
      return Response.json({ ok: true });
    });

    const view = await mountChat();

    // User types and sends within the 600 ms debounce window; Composer clears
    // optimistically via onDraftChange('') right before calling onSend.
    act(() => {
      mocks.composer!.onDraftChange?.('hello world');
      mocks.composer!.onDraftChange?.('');
    });
    await act(async () => {
      await mocks.composer!.onSend('hello world');
    });

    // Advance past the 600 ms debounce window and unmount the page.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    view.unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });

    expect(draftPuts).toEqual([]);
  });

  it('saves new input typed while a send is in flight without a duplicate 600 ms PUT', async () => {
    vi.useFakeTimers();
    const draftPuts: Array<{ text: string; expected_updated_at: string | null }> = [];
    const postReply = deferred<Response>();
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path.includes(`/api/sessions/${SESSION}/bootstrap`)) {
        return Response.json(bootstrapPayload());
      }
      if (path === `/api/sessions/${SESSION}/messages` && method === 'POST') {
        return postReply.promise;
      }
      if (path === `/api/sessions/${SESSION}/draft` && method === 'PUT') {
        const body = JSON.parse(String(init?.body)) as { text: string; expected_updated_at: string | null };
        draftPuts.push(body);
        return Response.json({
          ok: true,
          draft: { text: body.text, updated_at: `rev-put-${draftPuts.length}` },
        });
      }
      if (path.includes('/turn-state')) return Response.json(idleTurnState);
      if (path.includes('/queue')) return Response.json({ queued: [] });
      if (path.includes('/activity')) return Response.json({ items: [], running: false });
      return Response.json({ ok: true });
    });

    await mountChat();

    let sendPromise!: Promise<boolean | void>;
    act(() => {
      mocks.composer!.onDraftChange?.('first message');
      mocks.composer!.onDraftChange?.('');
      sendPromise = mocks.composer!.onSend('first message');
    });

    // User begins typing a new draft before the send POST resolves.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
      mocks.composer!.onDraftChange?.('typed while sending');
    });

    await act(async () => {
      postReply.resolve(Response.json({
        id: 'msg-1',
        session_id: SESSION,
        platform: 'avibe',
        author: 'user',
        type: 'user',
        source: 'user',
        text: 'first message',
        content: {},
        metadata: {},
        created_at: '2026-12-03T01:00:00Z',
        updated_at: '2026-12-03T01:00:00Z',
        delivered_at: '2026-12-03T01:00:00Z',
        read_at: null,
        draft_advanced: true,
        draft: { text: '', updated_at: 'rev-clear-inflight' },
      }, { status: 202 }));
      await sendPromise;
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });

    expect(draftPuts).toEqual([
      { text: 'typed while sending', expected_updated_at: 'rev-clear-inflight', quote: null },
    ]);
  });

  it('still saves new input typed after an accepted send has reconciled', async () => {
    vi.useFakeTimers();
    const draftPuts: Array<{ text: string; expected_updated_at: string | null }> = [];
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path.includes(`/api/sessions/${SESSION}/bootstrap`)) {
        return Response.json(bootstrapPayload());
      }
      if (path === `/api/sessions/${SESSION}/messages` && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as { text: string };
        return Response.json({
          id: 'msg-1',
          session_id: SESSION,
          platform: 'avibe',
          author: 'user',
          type: 'user',
          source: 'user',
          text: body.text,
          content: {},
          metadata: {},
          created_at: '2026-12-03T01:00:00Z',
          updated_at: '2026-12-03T01:00:00Z',
          delivered_at: '2026-12-03T01:00:00Z',
          read_at: null,
          draft_advanced: true,
          draft: { text: '', updated_at: 'rev-clear-after' },
        }, { status: 202 });
      }
      if (path === `/api/sessions/${SESSION}/draft` && method === 'PUT') {
        const body = JSON.parse(String(init?.body)) as { text: string; expected_updated_at: string | null };
        draftPuts.push(body);
        return Response.json({
          ok: true,
          draft: { text: body.text, updated_at: `rev-put-${draftPuts.length}` },
        });
      }
      if (path.includes('/turn-state')) return Response.json(idleTurnState);
      if (path.includes('/queue')) return Response.json({ queued: [] });
      if (path.includes('/activity')) return Response.json({ items: [], running: false });
      return Response.json({ ok: true });
    });

    await mountChat();

    act(() => {
      mocks.composer!.onDraftChange?.('first message');
      mocks.composer!.onDraftChange?.('');
    });
    await act(async () => {
      await mocks.composer!.onSend('first message');
    });

    // User types a new draft after the send has already reconciled.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
      mocks.composer!.onDraftChange?.('typed after reconcile');
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(700);
    });

    expect(draftPuts).toEqual([
      { text: 'typed after reconcile', expected_updated_at: 'rev-clear-after', quote: null },
    ]);
  });

  it('preserves a follow-up draft autosaved before a delayed send response arrives', async () => {
    vi.useFakeTimers();
    const draftPuts: Array<{ text: string; expected_updated_at: string | null }> = [];
    const postReply = deferred<Response>();
    let serverDraft: { text: string; updated_at: string | null } = {
      text: '',
      updated_at: 'rev-clear-delayed',
    };
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path.includes(`/api/sessions/${SESSION}/bootstrap`)) {
        return Response.json(bootstrapPayload());
      }
      if (path === `/api/sessions/${SESSION}/messages` && method === 'POST') {
        return postReply.promise;
      }
      if (path === `/api/sessions/${SESSION}/draft` && method === 'PUT') {
        const body = JSON.parse(String(init?.body)) as { text: string; expected_updated_at: string | null };
        draftPuts.push(body);
        if (body.expected_updated_at !== serverDraft.updated_at) {
          return Response.json({
            ok: false,
            code: 'draft_conflict',
            draft: serverDraft,
          }, { status: 409 });
        }
        serverDraft = { text: body.text, updated_at: `rev-followup-${draftPuts.length}` };
        return Response.json({ ok: true, draft: serverDraft });
      }
      if (path.includes('/turn-state')) return Response.json(idleTurnState);
      if (path.includes('/queue')) return Response.json({ queued: [] });
      if (path.includes('/activity')) return Response.json({ items: [], running: false });
      return Response.json({ ok: true });
    });

    await mountChat();

    let sendPromise!: Promise<boolean | void>;
    act(() => {
      mocks.composer!.onDraftChange?.('first message');
      mocks.composer!.onDraftChange?.('');
      sendPromise = mocks.composer!.onSend('first message');
    });

    // User types a follow-up while the POST response is delayed > 600 ms.
    // First autosave conflicts with the server's send-clear revision; the next
    // keystroke rebases onto it and autosaves cleanly before POST returns.
    act(() => {
      mocks.composer!.onDraftChange?.('follow up');
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(650);
    });
    act(() => {
      mocks.composer!.onDraftChange?.('follow up!');
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(650);
    });

    // Delayed POST /messages response arrives with the earlier send-clear draft.
    await act(async () => {
      postReply.resolve(Response.json({
        id: 'msg-1',
        session_id: SESSION,
        platform: 'avibe',
        author: 'user',
        type: 'user',
        source: 'user',
        text: 'first message',
        content: {},
        metadata: {},
        created_at: '2026-12-03T01:00:00Z',
        updated_at: '2026-12-03T01:00:00Z',
        delivered_at: '2026-12-03T01:00:00Z',
        read_at: null,
        draft_advanced: true,
        draft: { text: '', updated_at: 'rev-clear-delayed' },
      }, { status: 202 }));
      await sendPromise;
    });

    // Next edit must base on the autosaved follow-up revision, not rev-clear-delayed.
    act(() => {
      mocks.composer!.onDraftChange?.('follow up! more');
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(650);
    });

    expect(draftPuts).toEqual([
      { text: 'follow up', expected_updated_at: null, quote: null },
      { text: 'follow up!', expected_updated_at: 'rev-clear-delayed', quote: null },
      { text: 'follow up! more', expected_updated_at: 'rev-followup-2', quote: null },
    ]);
  });
});

describe('the message he quotes', () => {
  const REPORT = {
    id: 'report', session_id: SESSION, platform: 'avibe', author: 'agent', type: 'result', source: 'agent', author_id: null, author_name: null,
    text: '**All** seven are in.\n\nTwo things are open.', content: {}, metadata: {}, created_at: '2026-12-03T00:59:00Z',
    updated_at: '2026-12-03T00:59:00Z', delivered_at: null, read_at: '2026-12-03T00:59:00Z',
  };
  type Sent = { quote?: unknown; text: string; expected_updated_at?: string | null };
  const serve = (over: { draft?: object; send?: () => Response; react?: (emoji: string | null) => Response | Promise<Response> } = {}) => {
    const puts: Sent[] = [];
    const posts: Sent[] = [];
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) as Sent : { text: '' };
      if (path.endsWith('/report/reaction')) return over.react!((body as unknown as { emoji: string | null }).emoji);
      if (path.includes('/bootstrap')) return Response.json({ ...bootstrapPayload(), messages: [REPORT], ...(over.draft ? { draft: over.draft } : {}) });
      if (path === `/api/sessions/${SESSION}/messages` && method === 'POST') {
        posts.push(body);
        return over.send?.() ?? Response.json({
          ...REPORT, id: 'mine', author: 'user', type: 'user', source: 'user', text: body.text,
          quote: { message_id: 'report', number: null, author: 'agent', author_name: null, at: REPORT.created_at, state: 'ok', text: 'From the instance' },
          draft_advanced: true, draft: { text: '', updated_at: 'rev-clear' },
        }, { status: 202 });
      }
      if (path.endsWith('/draft') && method === 'PUT') {
        puts.push(body);
        const target = body.quote as { message_id: string; text: string | null } | null;
        const quote = target && { message_id: target.message_id, number: 9, author: 'agent', author_name: null, at: REPORT.created_at, state: 'ok', text: target.text ?? 'All seven are in.', selection: target.text };
        if (quote?.text === 'Login slow') Object.assign(quote, { text: 'Login | slow', selection: 'Login | slow' });
        return Response.json({ ok: true, draft: { text: body.text, updated_at: `rev-${puts.length}`, ...(quote ? { quote } : {}) } });
      }
      if (path.endsWith('/draft')) return Response.json({ text: '', updated_at: 'rev-clear' });
      if (path.includes('/turn-state')) return Response.json(idleTurnState);
      if (path.includes('/queue')) return Response.json({ queued: [] });
      if (path.includes('/activity')) return Response.json({ items: [], running: false });
      return Response.json({ ok: true });
    });
    return { puts, posts };
  };
  const bubble = () => document.querySelector('[data-message-id="report"] [data-message-bubble]')!;
  const above = () => document.querySelector('[data-draft-quote]')?.textContent ?? null;
  const settle = (ms: number) => act(async () => void await vi.advanceTimersByTimeAsync(ms));
  const choose = () => {
    fireEvent.click(bubble());
    fireEvent.click(screen.getByRole('button', { name: 'chat.selection.quote' }));
  };

  it('waits above the box after a tap on the bubble, is kept with the draft, and goes with the next message once', async () => {
    vi.useFakeTimers();
    const { puts, posts } = serve();
    await mountChat();
    expect(above()).toBeNull();
    choose();
    expect(above()).toBe('All seven are in.');
    expect(document.querySelector('[data-message-bar]')).toBeNull();
    await settle(700);
    expect(puts.map(({ text, quote }) => ({ text, quote }))).toEqual([{ text: 'typed so far', quote: { message_id: 'report', text: null } }]);
    // The draft is both, whichever of them changed.
    act(() => mocks.composer!.onDraftChange?.('typed so far, and more'));
    await settle(700);
    expect(puts[1]).toMatchObject({ text: 'typed so far, and more', quote: { message_id: 'report', text: null } });

    act(() => mocks.composer!.onDraftChange?.(''));
    let sending!: Promise<unknown>;
    act(() => {
      sending = Promise.resolve(mocks.composer!.onSend('Which ones?'));
    });
    expect(above()).toBeNull();
    expect(document.querySelectorAll('[data-own-bubble] [data-message-quote]')[0]?.textContent).toBe('All seven are in.');
    await act(async () => void await sending);
    await settle(700);
    expect(posts.map((each) => each.quote)).toEqual([{ message_id: 'report', text: null }]);
    expect(document.querySelector('[data-own-bubble] [data-message-quote]')?.textContent).toBe('From the instance');
    await act(async () => void await mocks.composer!.onSend('And then?'));
    expect('quote' in posts[1]).toBe(false);
  });

  it('comes back above the box when the message is refused', async () => {
    vi.useFakeTimers();
    serve({ send: () => Response.json({ error: 'busy' }, { status: 503 }) });
    await mountChat();
    choose();
    act(() => mocks.composer!.onDraftChange?.(''));
    await act(async () => void await mocks.composer!.onSend('Which ones?'));
    await settle(1_000);
    expect(above()).toBe('All seven are in.');
  });

  it('is saved again when a picture without a word is refused with it, long after the box was emptied', async () => {
    vi.useFakeTimers();
    mocks.boxText = '';
    const reply = deferred<Response>();
    const { puts } = serve({ send: () => reply.promise as unknown as Response });
    await mountChat();
    choose();
    let sending!: Promise<unknown>;
    act(() => {
      sending = Promise.resolve(mocks.composer!.onSend('', [{ status: 'ready', kind: 'image', name: 'a.png', token: 't' }] as never));
      mocks.composer!.onDraftChange?.('');
    });
    await settle(1_000);
    expect(puts.at(-1)).toMatchObject({ text: '', quote: null });
    reply.resolve(Response.json({ error: 'busy', draft_advanced: false }, { status: 503 }));
    await act(async () => void await sending);
    await settle(1_000);
    expect(puts.at(-1)).toMatchObject({ text: '', quote: { message_id: 'report' } });
  });

  it('stands there again on another device, and goes when he puts it away', async () => {
    vi.useFakeTimers();
    const kept = { message_id: 'report', number: 9, author: 'agent', author_name: null, at: REPORT.created_at, state: 'ok', text: 'things are open', selection: 'things are open' };
    const { puts } = serve({ draft: { text: 'typed so far', updated_at: 'rev-0', quote: kept } });
    await mountChat();
    expect(above()).toBe('things are open');
    fireEvent.click(screen.getByRole('button', { name: 'chat.quote.drop' }));
    expect(above()).toBeNull();
    await settle(700);
    expect(puts.map(({ text, quote }) => ({ text, quote }))).toEqual([{ text: 'typed so far', quote: null }]);
  });

  it('is saved when he chose it while the message before was still on its way, though the box is empty', async () => {
    vi.useFakeTimers();
    const reply = deferred<Response>();
    const { puts } = serve({ send: () => reply.promise as unknown as Response });
    await mountChat();
    let sending!: Promise<unknown>;
    act(() => {
      mocks.composer!.onDraftChange?.('');
      sending = Promise.resolve(mocks.composer!.onSend('First'));
    });
    await settle(50);
    mocks.boxText = '';
    choose();
    await act(async () => {
      reply.resolve(Response.json({ ...REPORT, id: 'mine', author: 'user', type: 'user', text: 'First', draft_advanced: true, draft: { text: '', updated_at: 'rev-clear' } }, { status: 202 }));
      await sending;
    });
    await settle(1_000);
    expect(above()).toBe('All seven are in.');
    expect(puts.at(-1)?.quote).toEqual({ message_id: 'report', text: null });
  });

  it.each([['chosen', true], ['put away', false]])('is still %s after the page closed before the instance was told', async (_, chosen) => {
    vi.useFakeTimers();
    const kept = { message_id: 'report', number: 9, author: 'agent', author_name: null, at: REPORT.created_at, state: 'ok', text: 'things are open', selection: 'things are open' };
    const over = chosen ? {} : { draft: { text: 'typed so far', updated_at: 'rev-0', quote: kept } };
    serve(over);
    await mountChat();
    if (chosen) choose();
    else fireEvent.click(screen.getByRole('button', { name: 'chat.quote.drop' }));
    window.dispatchEvent(new Event('pagehide'));
    const left = { ...window.localStorage };
    // An older page finds the words he typed, and nothing it cannot read.
    expect(Object.values(left).filter((each) => String(each).includes('typed so far')).map((each) => JSON.parse(String(each)).text)).toContain('typed so far');
    cleanup();
    await settle(1_000);
    // Another page, which knows only what the device and the instance have.
    sessionDraftQuotes.discardAll();
    window.localStorage.clear();
    for (const [key, value] of Object.entries(left)) window.localStorage.setItem(key, String(value));
    const { puts } = serve(over);
    await mountChat();
    await settle(1_000);
    expect(above()).toBe(chosen ? 'All seven are in.' : null);
    expect(puts.at(-1)?.quote).toEqual(chosen ? { message_id: 'report', text: null } : null);
  });

  it('that left with a message is not brought back by a read from before the instance had it', async () => {
    vi.useFakeTimers();
    const kept = { message_id: 'report', number: 9, author: 'agent', author_name: null, at: REPORT.created_at, state: 'ok', text: 'things are open', selection: 'things are open' };
    const reply = deferred<Response>();
    serve({ draft: { text: '', updated_at: 'rev-0', quote: kept }, send: () => reply.promise as unknown as Response });
    const view = await mountChat();
    expect(above()).toBe('things are open');
    act(() => {
      mocks.composer!.onDraftChange?.('');
      void mocks.composer!.onSend('Which?');
    });
    view.unmount();
    await mountChat(); // Away and back: the instance still has the draft from before.
    await settle(100);
    expect(above()).toBeNull();
    await act(async () => {
      reply.resolve(Response.json({ ...REPORT, id: 'mine', author: 'user', type: 'user', text: 'Which?', draft_advanced: true, draft: { text: '', updated_at: 'rev-clear' } }, { status: 202 }));
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(above()).toBeNull();
  });

  it('is told again when another device changed the draft in between', async () => {
    vi.useFakeTimers();
    const { puts } = serve();
    const real = mocks.apiFetch.getMockImplementation()!;
    let refused = 0;
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith('/draft') && init?.method === 'PUT' && refused === 0) {
        refused += 1;
        return Response.json({ ok: false, code: 'draft_conflict', draft: { text: 'typed so far', updated_at: 'rev-other' } }, { status: 409 });
      }
      return real(path, init);
    });
    await mountChat();
    choose();
    await settle(700);
    act(() => mocks.composer!.onDraftChange?.('typed so far!'));
    await settle(700);
    expect(puts.at(-1)).toMatchObject({ text: 'typed so far!', expected_updated_at: 'rev-other', quote: { message_id: 'report', text: null } });
    expect(above()).toBe('All seven are in.');
  });

  it.each([
    ['goes again with it', 'things are open', undefined, null],
    ['goes again with it, though the instance tells the words more exactly', 'Login slow', undefined, null],
    ['stays with the other sentence he has picked since', 'things are open', 'seven are in', 'seven are in'],
    ['stays when he has put the quote away since', 'things are open', null, null],
    ['stays with the sentence he has picked since, where it had none', null, 'seven are in', 'seven are in'],
  ])('returns with a message no page saw answered, and when the instance had it after all it %s', async (_, sent, since, shown) => {
    vi.useFakeTimers();
    const sentence = (text: string) => ({ message_id: 'report', number: 9, author: 'agent', author_name: null, at: REPORT.created_at, state: 'ok' as const, text, selection: text });
    serve();
    const real = mocks.apiFetch.getMockImplementation()!;
    let had: object[] = [];
    mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => (
      path.includes('/messages?') ? Response.json({ messages: had, next_after_id: null, next_before_id: null }) : real(path, init)));
    window.localStorage.setItem(`${UNACKNOWLEDGED_SEND_PREFIX}${SESSION}:lost`, JSON.stringify({
      version: 1, sessionId: SESSION, clientId: 'lost', principal: 'remote:user-a', text: 'Which ones?', attachments: [], sentAt: Date.now(),
      ...(sent ? { quote: sentence(sent) } : {}),
    }));
    await mountChat();
    await settle(2_000);
    expect(above()).toBe(sent === 'Login slow' ? 'Login | slow' : sent);
    if (since !== undefined) act(() => sessionDraftQuotes.set(SESSION, since === null ? null : sentence(since)));
    had = [REPORT, { ...REPORT, id: 'mine', author: 'user', type: 'user', source: 'user', text: 'Which ones?', metadata: { client_message_id: 'lost' }, created_at: '2026-12-03T01:00:00Z' }];
    act(() => void window.dispatchEvent(new Event('online')));
    await settle(60_000);
    expect(document.querySelector('[data-message-id="mine"]')).not.toBeNull();
    expect(above()).toBe(shown);
    expect(mocks.withdrawUnsent).toHaveBeenCalledTimes(since === undefined ? 1 : 0);
  });

  /** He selects words in the report and taps 「引用」. */
  const quoteWords = (words: string) => {
    const walker = document.createTreeWalker(bubble(), NodeFilter.SHOW_TEXT);
    let node = walker.nextNode() as Text;
    while (!node.data.includes(words)) node = walker.nextNode() as Text;
    const range = document.createRange();
    range.setStart(node, node.data.indexOf(words));
    range.setEnd(node, node.data.indexOf(words) + words.length);
    const box = { top: 10, bottom: 20, left: 0, right: 50, width: 50, height: 10 };
    Object.assign(range, { getBoundingClientRect: () => box, getClientRects: () => [box] });
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false, rangeCount: 1, toString: () => words, getRangeAt: () => range, removeAllRanges: () => undefined,
    } as unknown as Selection);
    fireEvent(document, new Event('selectionchange'));
    act(() => vi.advanceTimersByTime(200));
    fireEvent.click(screen.getByRole('button', { name: 'chat.selection.quote' }));
    vi.mocked(window.getSelection).mockRestore();
  };
  const two = [{ message_id: 'report', text: 'seven are in' }, { message_id: 'report', text: 'things are open' }];

  it('takes selected words into his text, and says with the draft and the message which they are', async () => {
    vi.useFakeTimers();
    mocks.boxText = 'Which ';
    const { puts, posts } = serve();
    await mountChat();
    quoteWords('things are open');
    mocks.boxText += ', and ';
    quoteWords('seven are in');
    expect(mocks.boxText).toBe('Which “things are open”, and “seven are in”');
    expect(above()).toBeNull();
    await settle(700);
    expect(puts.at(-1)).toMatchObject({ text: mocks.boxText, quote: null, passages: [...two].reverse() });
    // Changed in the box, it is his own.
    act(() => mocks.composer!.onDraftChange?.('Which “things”, and “seven are in”'));
    await settle(700);
    expect(puts.at(-1)).toMatchObject({ passages: [two[0]] });
    act(() => mocks.composer!.onDraftChange?.(''));
    const words = 'Which “things are open”, and “seven are in”';
    let sending!: Promise<unknown>;
    act(() => { sending = Promise.resolve(mocks.composer!.onSend(words)); });
    expect(Array.from(document.querySelectorAll('[data-passage]'), (each) => each.textContent)).toEqual(['“things are open”', '“seven are in”']);
    await act(async () => void await sending);
    expect(posts[0]).toMatchObject({ text: words, passages: [...two].reverse() });
    // The same words typed later are his own.
    await act(async () => void await mocks.composer!.onSend(words));
    expect(posts[1]).not.toHaveProperty('passages');
    await settle(700);
  });

  it('knows the words again after a refusal, on another device, and after a message comes back out of the queue', async () => {
    vi.useFakeTimers();
    let refuse = true;
    const { posts } = serve({
      draft: { text: '“seven are in”?', updated_at: 'rev-0', passages: [two[0]] },
      send: () => (refuse ? Response.json({ error: 'busy' }, { status: 503 }) : Response.json({ ...REPORT, id: 'mine', author: 'user', type: 'user' }, { status: 202 })),
    });
    await mountChat();
    act(() => mocks.composer!.onDraftChange?.(''));
    await act(async () => void await mocks.composer!.onSend('“seven are in”?'));
    refuse = false;
    await act(async () => void await mocks.composer!.onSend('“seven are in”? Really?'));
    expect(posts.map((each) => (each as { passages?: unknown }).passages)).toEqual([[two[0]], [two[0]]]);
    await settle(700);
  });

  it('wears his emoji with the tap, and the last tap is the last one sent', async () => {
    vi.useFakeTimers();
    const answers: Array<[string | null, (value: Response) => void]> = [];
    serve({ react: (emoji) => new Promise((resolve) => { answers.push([emoji, resolve]); }) });
    await mountChat();
    const [thumb, heart] = AT_HAND;
    const tap = (emoji: string) => {
      fireEvent.click(bubble());
      fireEvent.click(within(document.querySelector<HTMLElement>('[data-message-bar]')!).getByRole('button', { name: emoji }));
    };
    const worn = () => Array.from(document.querySelectorAll('[data-reaction]'), (each) => each.getAttribute('data-reaction'));
    tap(thumb);
    expect(worn()).toEqual([thumb]);
    await settle(700);
    tap(heart);
    expect(worn()).toEqual([heart]);
    // The second waits for the first: side by side the instance could save them the other way round.
    expect(answers.map(([emoji]) => emoji)).toEqual([thumb]);
    await act(async () => {
      answers[0][1](Response.json({ reactions: [{ emoji: thumb, by: 'user', mine: true }] }));
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(worn()).toEqual([heart]);
    expect(answers.map(([emoji]) => emoji)).toEqual([thumb, heart]);
    await act(async () => {
      answers[1][1](Response.json({ reactions: [{ emoji: heart, by: 'user', mine: true }] }));
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(worn()).toEqual([heart]);
    await settle(700);
    tap(heart);
    expect(worn()).toEqual([]);
    await settle(10);
    expect(answers[2][0]).toBeNull();
    // Refused: what stood there stands there again.
    await act(async () => {
      answers[2][1](Response.json({ error: 'busy' }, { status: 503 }));
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(worn()).toEqual([heart]);
  });

  it('is not put on a message that says something else by now, and he is told so', async () => {
    vi.useFakeTimers();
    mocks.showToast.mockClear();
    serve({ react: () => Response.json({ error: { code: 'message_changed', message: 'changed' }, code: 'message_changed' }, { status: 409 }) });
    await mountChat();
    fireEvent.click(bubble());
    fireEvent.click(screen.getAllByRole('button', { name: AT_HAND[0] })[0]);
    expect(document.querySelectorAll('[data-reaction]')).toHaveLength(1);
    await settle(1_000);
    expect(document.querySelectorAll('[data-reaction]')).toHaveLength(0);
    expect(mocks.showToast.mock.calls.map(([words]) => words)).toEqual(['chat.react.changed']);
  });
});
