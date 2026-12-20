/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { SessionRuntimeState, WorkbenchSession } from '../../context/ApiContext';
import { ApiProvider } from '../../context/ApiContext';
import {
  createBoardReplyLocationState,
  envelopesApi,
  sessionDraftReplyCache,
  type EnvelopeRow,
} from '../../lib/board';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { UNACKNOWLEDGED_SEND_PREFIX, type UnacknowledgedSend } from '../../lib/unacknowledgedSends';
import type { ComposerAttachment, ComposerProps } from './Composer';

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  composer: null as ComposerProps | null,
  focusInput: vi.fn(),
  sessionWhiteboard: true,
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
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: mocks.capabilities,
    readerPrincipal: 'remote:user-a',
    sessionWhiteboard: mocks.sessionWhiteboard,
  }),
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
        withdrawUnsent: () => true,
        focusInput: mocks.focusInput,
      }));
      return <div data-testid="composer" />;
    },
  };
});

import { ChatPage } from './ChatPage';

const SESSION = 'ses_pm';
const REV = 'c'.repeat(64);

const askRow: EnvelopeRow = {
  message_id: 'm2',
  session_id: SESSION,
  session_title: null,
  lane_bot_handle: 'pm',
  bot_handle: 'pm',
  dispatched_by_session_id: null,
  dispatched_by_title: null,
  subject: '2.4 的更新公告写哪几项',
  expects: 'reply',
  when: 'whenever',
  created_at: '2026-12-20T10:00:00Z',
  answered_at: null,
  buttons: [],
  chosen: null,
  revision: REV,
};

const sessionRow: WorkbenchSession = {
  id: SESSION,
  scope_id: null,
  project_id: 'proj_1',
  title: '产品经理',
  agent_id: null,
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: null,
  model: null,
  reasoning_effort: null,
  status: 'active',
  pinned: false,
  agent_status: 'idle',
  workdir: null,
  native_session_id: null,
  created_at: '2026-12-20T09:00:00Z',
  updated_at: '2026-12-20T10:00:00Z',
  last_active_at: '2026-12-20T10:00:00Z',
  metadata: {},
};

const idleRuntime: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function installDefaultApi(
  onPostMessage: (body: Record<string, unknown>) => Response | Promise<Response>,
  envelopes: EnvelopeRow[] = [askRow],
) {
  mocks.apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const method = (init?.method ?? 'GET').toUpperCase();
    if (path === `/api/sessions/${SESSION}/bootstrap`) {
      return jsonRes({
        session: sessionRow,
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: 'vibey',
        config: { ui: {} },
        messages: [
          {
            id: 'm2',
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
            text: '公告里写哪几项？',
            content: {},
            metadata: {},
            created_at: '2026-12-20T10:00:00Z',
            updated_at: '2026-12-20T10:00:00Z',
            delivered_at: '2026-12-20T10:00:00Z',
            read_at: null,
          },
        ],
        next_after_id: null,
        next_before_id: null,
        queued: [],
        draft: { text: '', updated_at: null },
        turn_state: idleRuntime,
      });
    }
    if (path.startsWith(`/api/sessions/${SESSION}/messages`) && method === 'POST') {
      const parsed = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
      return onPostMessage(parsed);
    }
    if (path.startsWith(`/api/sessions/${SESSION}/messages`)) {
      return jsonRes({ messages: [], next_after_id: null, next_before_id: null });
    }
    if (path === '/api/inbox/envelopes') {
      return jsonRes({ enabled: true, rows: envelopes, truncated: false });
    }
    if (path === `/api/sessions/${SESSION}/turn-state`) {
      return jsonRes(idleRuntime);
    }
    if (path === `/api/sessions/${SESSION}/queue`) {
      return jsonRes({ queued: [] });
    }
    if (path === `/api/sessions/${SESSION}/browser-handovers`) {
      return jsonRes({ handovers: [] });
    }
    if (path === `/api/sessions/${SESSION}/mark-read`) {
      return jsonRes({ updated: 0, unread_counts: {} });
    }
    if (path === `/api/sessions/${SESSION}/draft`) {
      return jsonRes({ ok: true, draft: { text: '', updated_at: null } });
    }
    if (path === '/api/bots') {
      return jsonRes({ bots: [], can_manage: true });
    }
    if (path === '/api/config') {
      return jsonRes({ ui: {} });
    }
    return jsonRes({});
  });
}

function renderChat(initialEntry: string | { pathname: string; search?: string; state?: unknown }) {
  return render(
    <ApiProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>
    </ApiProvider>,
  );
}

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

beforeEach(async () => {
  mocks.apiFetch.mockReset();
  mocks.composer = null;
  mocks.focusInput.mockReset();
  mocks.sessionWhiteboard = true;
  sessionDraftReplyCache.reopen();
  sessionDraftReplyCache.clear(SESSION);
  window.localStorage.clear();
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: 'visible',
  });
  vi.stubGlobal('WebSocket', MockWebSocket);
  vi.stubGlobal('EventSource', MockEventSource);
  vi.stubGlobal('ResizeObserver', MockResizeObserver);
  // Deep-linking to ?msg= centers the target row in a rAF callback; jsdom lacks
  // both CSS.escape and Element.prototype.scrollIntoView.
  vi.stubGlobal('CSS', { escape: (value: string) => value });
  Element.prototype.scrollIntoView = vi.fn();
  setLocalSnapshotPrincipal('remote:user-a');
  await clearLocalSnapshots();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionDraftReplyCache.clear(SESSION);
  window.localStorage.clear();
});

describe('ChatPage reply chip integration', () => {
  it('sends the exact bound body (with files when staged, never quick_reply_for) and clears the chip on accept', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      return jsonRes({
        id: 'u1',
        scope_id: null,
        session_id: SESSION,
        platform: 'avibe',
        author: 'user',
        type: 'user',
        source: 'user',
        author_id: 'remote:user-a',
        author_name: null,
        native_message_id: null,
        parent_native_message_id: null,
        text: body.text,
        content: body.content ?? {},
        metadata: body.metadata ?? {},
        created_at: '2026-12-20T10:05:00Z',
        updated_at: '2026-12-20T10:05:00Z',
        delivered_at: '2026-12-20T10:05:00Z',
        read_at: null,
        draft_advanced: false,
      }, 201);
    });

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    const attachment: ComposerAttachment = {
      localId: 'loc_1',
      token: 'tok_items',
      name: '2.4-公告候选.md',
      mime: 'text/markdown',
      size: 3200,
      kind: 'file',
      url: '/api/media/tok_items',
      status: 'ready',
    };

    await act(async () => {
      const ok = await mocks.composer!.onSend('写前四项', [attachment]);
      expect(ok).not.toBe(false);
    });

    expect(sentBodies).toHaveLength(1);
    const body = sentBodies[0]!;
    expect(body.text).toBe('写前四项');
    expect(body.in_reply_to).toBe('m2');
    expect(typeof body.operation_id).toBe('string');
    expect((body.operation_id as string).length).toBeGreaterThan(0);
    expect(body.revision).toBe(REV);
    expect((body.metadata as Record<string, unknown>).input_surface).toBe('board');
    expect('quick_reply_for' in (body.metadata as Record<string, unknown>)).toBe(false);
    expect((body.content as { attachments?: unknown[] }).attachments).toEqual([
      expect.objectContaining({ token: 'tok_items', name: '2.4-公告候选.md' }),
    ]);

    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
    expect(sessionDraftReplyCache.read(SESSION)).toBeNull();
  });

  it('drops the chip on 409 stale, shows live.reply.stale, and sends the next attempt as an ordinary message', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      if (sentBodies.length === 1) {
        return jsonRes({ answer: { outcome: 'stale', request_id: 'm2' } }, 409);
      }
      return jsonRes({ id: 'u2', text: body.text, author: 'user', type: 'user', content: {}, metadata: {}, created_at: '2026-12-20T10:06:00Z', updated_at: '2026-12-20T10:06:00Z' }, 201);
    });

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    await act(async () => {
      const result = await mocks.composer!.onSend('写前四项');
      expect(result).toBe(false);
    });

    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
    expect(screen.getByRole('alert').textContent).toBe('live.reply.stale');
    expect(sessionDraftReplyCache.read(SESSION)).toBeNull();

    // Resending goes out as an ordinary message with no in_reply_to/operation_id/revision.
    await act(async () => {
      await mocks.composer!.onSend('写前四项');
    });
    expect(sentBodies).toHaveLength(2);
    expect('in_reply_to' in sentBodies[1]!).toBe(false);
    expect('operation_id' in sentBodies[1]!).toBe(false);
    expect('revision' in sentBodies[1]!).toBe(false);
  });

  it('reuses operation_id on retryable failure, resets it on 409 operation_conflict, and disarms cleanly on ×', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      if (sentBodies.length === 1) return jsonRes({ error: 'busy' }, 503);
      if (sentBodies.length === 2) return jsonRes({ error: { code: 'operation_conflict' } }, 409);
      return jsonRes({ id: 'u3', text: body.text, author: 'user', type: 'user', content: {}, metadata: {}, created_at: '2026-12-20T10:07:00Z', updated_at: '2026-12-20T10:07:00Z' }, 201);
    });

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 1st attempt: 503 -> chip restored, operation_id preserved.
    await act(async () => {
      expect(await mocks.composer!.onSend('写前四项')).toBe(false);
    });
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 2nd attempt (same text): reuses exact same operation_id, gets 409 operation_conflict -> resets op id.
    await act(async () => {
      expect(await mocks.composer!.onSend('写前四项')).toBe(false);
    });
    expect(sentBodies[1]!.operation_id).toBe(sentBodies[0]!.operation_id);
    expect(screen.getByRole('alert').textContent).toBe('live.reply.conflict');
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 3rd attempt: gets a fresh operation_id and succeeds.
    await act(async () => {
      expect(await mocks.composer!.onSend('写前四项')).not.toBe(false);
    });
    expect(sentBodies[2]!.operation_id).not.toBe(sentBodies[0]!.operation_id);
  });

  it('does not arm on ?msg= alone, on × dismiss, or when sessionWhiteboard is false', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      return jsonRes({ id: 'u4', text: body.text, author: 'user', type: 'user', content: {}, metadata: {}, created_at: '2026-12-20T10:08:00Z', updated_at: '2026-12-20T10:08:00Z' }, 201);
    });

    // 1. Direct ?msg=m2 without router state or persisted draft -> never arms.
    const view1 = renderChat(`/chat/${SESSION}?msg=m2`);
    await waitFor(() => expect(mocks.composer).not.toBeNull());
    expect(mocks.composer!.replyTarget).toBeNull();
    view1.unmount();

    // 2. Armed from row, then dismissed via × -> returns focus to composer input and sends ordinarily.
    const view2 = renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));
    act(() => {
      mocks.composer!.onDismissReply?.();
    });
    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
    expect(mocks.focusInput).toHaveBeenCalledTimes(1);
    await act(async () => {
      await mocks.composer!.onSend('普通消息');
    });
    expect('in_reply_to' in sentBodies[0]!).toBe(false);
    view2.unmount();

    // 3. Board disabled (`sessionWhiteboard: false`) -> never arms even with router state.
    mocks.sessionWhiteboard = false;
    mocks.apiFetch.mockClear();
    installDefaultApi(() => jsonRes({ id: 'u5' }, 201));
    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });
    await waitFor(() => expect(mocks.composer).not.toBeNull());
    expect(mocks.composer!.replyTarget).toBeNull();
    expect(mocks.composer!.replyClosed).toBe(false);
    expect(mocks.composer!.replyAnnouncement).toBeNull();
    await act(async () => {
      await mocks.composer!.onSend('开关关闭时发普通消息');
    });
    expect(mocks.composer!.replyTarget).toBeNull();
    expect(mocks.composer!.replyClosed).toBe(false);
    expect(mocks.composer!.replyAnnouncement).toBeNull();
    const envelopeCalls = mocks.apiFetch.mock.calls.filter(([p]) => p === '/api/inbox/envelopes');
    expect(envelopeCalls).toHaveLength(0);
  });

  it('recovers the reply chip and reuses operation_id when a bound send is torn down mid-flight', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      return jsonRes({
        id: 'u_recovered',
        text: body.text,
        author: 'user',
        type: 'user',
        content: {},
        metadata: body.metadata ?? {},
        created_at: '2026-12-20T10:09:00Z',
        updated_at: '2026-12-20T10:09:00Z',
      }, 201);
    });

    // Simulate a previous tab torn down while a bound POST was in flight (unacknowledged record
    // left in localStorage with no live Web Lock, and sessionDraftReplyCache already cleared).
    const recoveredRecord: UnacknowledgedSend = {
      version: 1,
      sessionId: SESSION,
      clientId: 'cli_lost_1',
      principal: 'remote:user-a',
      text: '写前四项',
      attachments: [],
      sentAt: Date.now() - 5_000,
      boundReply: {
        sessionId: SESSION,
        messageId: 'm2',
        subject: askRow.subject,
        revision: REV,
        operationId: 'op-recovered-123',
      },
    };
    window.localStorage.setItem(
      `${UNACKNOWLEDGED_SEND_PREFIX}${encodeURIComponent(SESSION)}:${encodeURIComponent(recoveredRecord.clientId)}`,
      JSON.stringify(recoveredRecord),
    );

    renderChat(`/chat/${SESSION}`);

    // Recovery restores the reply chip alongside the unacknowledged draft.
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));
    expect(sessionDraftReplyCache.read(SESSION)?.messageId).toBe('m2');

    // Retrying the recovered words sends bound with the exact recovered operation_id.
    await act(async () => {
      const ok = await mocks.composer!.onSend('写前四项');
      expect(ok).not.toBe(false);
    });
    expect(sentBodies).toHaveLength(1);
    expect(sentBodies[0]!.in_reply_to).toBe('m2');
    expect(sentBodies[0]!.operation_id).toBe('op-recovered-123');
    expect(sentBodies[0]!.revision).toBe(REV);
    expect((sentBodies[0]!.metadata as Record<string, unknown>).input_surface).toBe('board');
  });

  it('preserves chip and mints a fresh operation_id on a retired duplicate replay (original_outcome=null + dispatch_error)', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      if (sentBodies.length === 1) {
        return jsonRes({ error: 'controller down' }, 503);
      }
      if (sentBodies.length === 2) {
        return jsonRes({
          answer: {
            operation_id: body.operation_id,
            request_id: 'm2',
            outcome: 'duplicate',
            original_outcome: null,
            dispatch_error: 'internal_dispatch_rejected_503',
          },
        }, 200);
      }
      return jsonRes({
        id: 'u_fresh',
        text: body.text,
        author: 'user',
        type: 'user',
        content: {},
        metadata: body.metadata ?? {},
        created_at: '2026-12-20T10:10:00Z',
        updated_at: '2026-12-20T10:10:00Z',
      }, 201);
    });

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 1st attempt fails with 503 -> preserves chip and operation_id.
    await act(async () => {
      expect(await mocks.composer!.onSend('写前四项')).toBe(false);
    });
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 2nd attempt reuses operation_id and gets HTTP 200 retired duplicate -> must NOT confirm/clear;
    // must restore chip + return false + reset operation_id so a fresh retry can execute.
    await act(async () => {
      expect(await mocks.composer!.onSend('写前四项')).toBe(false);
    });
    expect(sentBodies[1]!.operation_id).toBe(sentBodies[0]!.operation_id);
    expect(screen.getByRole('alert').textContent).toBe('live.reply.conflict');
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 3rd attempt uses a fresh operation_id and succeeds.
    await act(async () => {
      expect(await mocks.composer!.onSend('写前四项')).not.toBe(false);
    });
    expect(sentBodies[2]!.operation_id).not.toBe(sentBodies[0]!.operation_id);
    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
  });

  it('clears text and chip silently without error on a still-pending duplicate (202 dispatch_pending)', async () => {
    installDefaultApi((body) => jsonRes({
      answer: {
        operation_id: body.operation_id,
        request_id: 'm2',
        outcome: 'duplicate',
        original_outcome: null,
      },
      dispatch_error: 'dispatch_pending',
    }, 202));

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    await act(async () => {
      const result = await mocks.composer!.onSend('写前四项');
      expect(result).not.toBe(false);
    });

    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('sends a files-only bound reply with empty text and keys retry operation_id by ordered file tokens', async () => {
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      if (sentBodies.length === 1) return jsonRes({ error: 'busy' }, 503);
      return jsonRes({
        id: 'u_files_only',
        text: body.text,
        author: 'user',
        type: 'user',
        content: body.content ?? {},
        metadata: body.metadata ?? {},
        created_at: '2026-12-20T10:11:00Z',
        updated_at: '2026-12-20T10:11:00Z',
      }, 201);
    });

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    const fileA: ComposerAttachment = {
      localId: 'loc_a',
      token: 'tok_a',
      name: 'a.pdf',
      mime: 'application/pdf',
      size: 1200,
      kind: 'file',
      url: '/api/media/tok_a',
      status: 'ready',
    };

    // 1st attempt fails with 503 -> restores chip, preserves operation_id.
    await act(async () => {
      expect(await mocks.composer!.onSend('', [fileA])).toBe(false);
    });
    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));

    // 2nd attempt retries exact same empty text + [tok_a] -> reuses exact same operation_id.
    await act(async () => {
      expect(await mocks.composer!.onSend('', [fileA])).not.toBe(false);
    });
    expect(sentBodies).toHaveLength(2);
    expect(sentBodies[1]!.text).toBe('');
    expect(sentBodies[1]!.in_reply_to).toBe('m2');
    expect(sentBodies[1]!.operation_id).toBe(sentBodies[0]!.operation_id);
    expect(sentBodies[1]!.revision).toBe(REV);
    expect((sentBodies[1]!.metadata as Record<string, unknown>).input_surface).toBe('board');
    expect((sentBodies[1]!.content as { text?: string; attachments?: unknown[] })).toEqual({
      text: '',
      attachments: [expect.objectContaining({ token: 'tok_a', name: 'a.pdf' })],
    });
    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
  });

  it('shows replyClosed in place when the ask closes meanwhile and clears it immediately on send', async () => {
    let askClosed = false;
    const sentBodies: Record<string, unknown>[] = [];
    installDefaultApi((body) => {
      sentBodies.push(body);
      return jsonRes({
        id: 'u_ordinary',
        text: body.text,
        author: 'user',
        type: 'user',
        content: {},
        metadata: {},
        created_at: '2026-12-20T10:12:00Z',
        updated_at: '2026-12-20T10:12:00Z',
      }, 201);
    });
    const baseImpl = mocks.apiFetch.getMockImplementation()!;
    mocks.apiFetch.mockImplementation(async (input: string, init?: RequestInit) => {
      if (input === '/api/inbox/envelopes') {
        return jsonRes({ enabled: true, rows: askClosed ? [] : [askRow], truncated: false });
      }
      if (input === '/api/inbox/envelopes/m2/dismiss' && init?.method === 'POST') {
        askClosed = true;
        return jsonRes({ ok: true });
      }
      return baseImpl(input, init);
    });

    renderChat({
      pathname: `/chat/${SESSION}`,
      search: '?msg=m2',
      state: createBoardReplyLocationState(askRow),
    });

    await waitFor(() => expect(mocks.composer?.replyTarget?.messageId).toBe('m2'));
    expect(mocks.composer?.replyClosed).toBe(false);

    // Ask closes meanwhile (cleared locally in the same tab -> triggers immediate verify).
    await new Promise((resolve) => setTimeout(resolve, 260));
    await act(async () => {
      await envelopesApi.dismiss('m2');
    });

    await waitFor(() => expect(mocks.composer?.replyTarget).toBeNull());
    expect(mocks.composer?.replyClosed).toBe(true);
    expect(mocks.composer?.replyAnnouncement).toBe('live.reply.closed');

    // Sending an ordinary message immediately clears the closed notice and sends without bound fields.
    await act(async () => {
      const ok = await mocks.composer!.onSend('普通消息');
      expect(ok).not.toBe(false);
    });
    await waitFor(() => expect(mocks.composer?.replyClosed).toBe(false));
    expect(sentBodies).toHaveLength(1);
    expect('in_reply_to' in sentBodies[0]!).toBe(false);
    expect('operation_id' in sentBodies[0]!).toBe(false);
    expect('revision' in sentBodies[0]!).toBe(false);
  });
});
