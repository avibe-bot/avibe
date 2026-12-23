/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type {
  MailCheckCard,
  SessionRuntimeState,
  VibeAgentBrief,
  WorkbenchEventHandlers,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import { MailChecksContext, useMailChecksSource } from '../../context/MailChecksContext';
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { forgetSessionUnacknowledgedSends } from '../../lib/unacknowledgedSends';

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
    getMailChecks: vi.fn(),
    answerMailCheck: vi.fn(),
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
  eventHandlers: [] as WorkbenchEventHandlers[],
  mailboxEnabled: true as boolean | undefined,
  intersectionCallbacks: [] as Array<(entries: IntersectionObserverEntry[]) => void>,
  composeTarget: null as { appendLine: (text: string) => boolean } | null,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts && typeof opts.address === 'string' ? `${key}:${opts.address}` : key,
    i18n: { language: 'en' },
  }),
}));

vi.mock('../../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/ApiContext')>()),
  useApi: () => mocks.api,
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/avibeFetch')>()),
  primeCloudToken: vi.fn(),
}));

vi.mock('../../context/ToastContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/ToastContext')>()),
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
    mailboxEnabled: mocks.mailboxEnabled,
    capabilities: {
      is_instance_owner: true,
      can_chat: true,
      can_manage_instance: true,
      can_use_show_pages: false,
      can_use_system: false,
      can_use_vault_secrets: false,
      can_manage_bots: true,
    },
  }),
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: (
    _target: unknown,
    compose?: { appendLine: (text: string) => boolean } | null,
  ) => {
    mocks.composeTarget = compose ?? null;
  },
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
import { DeferredMentionEditor } from './deferredMentionEditor';

const BOT_SESSION = 'ses_bot_release';

const defaultAgents: VibeAgentBrief[] = [
  {
    id: 'agt-vibey',
    name: 'vibey',
    backend: 'vibey',
    model: 'gemini-4-neon-high',
    reasoning_effort: 'high',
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
  scope_id: 'scope_bot_release',
  project_id: null,
  title: 'Release lead',
  agent_id: 'agt-vibey',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: null,
  model: null,
  reasoning_effort: null,
  status: 'active',
  agent_status: 'idle',
  pinned: false,
  workdir: '/work',
  native_session_id: null,
  created_at: '2026-12-23T06:00:00Z',
  updated_at: '2026-12-23T06:00:00Z',
  last_active_at: '2026-12-23T06:00:00Z',
  metadata: { kind: 'bot' },
});

const makeMsg = (): WorkbenchMessage => ({
  id: 'm1',
  scope_id: 'scope_bot_release',
  session_id: BOT_SESSION,
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: 'Release lead',
  text: 'Waiting for your confirmation.',
  content: {},
  metadata: {},
  created_at: '2026-12-23T06:00:00Z',
  delivered_at: '2026-12-23T06:00:00Z',
  read_at: '2026-12-23T06:00:00Z',
});

const makeCheck = (): MailCheckCard => ({
  instance_id: 'inst-harbor',
  key_id: 'key-1',
  address: 'harbor.avibe.email',
  cause: 'key',
  can_confirm: true,
  state: 'open',
  letters: 2,
  placed_at: '2026-12-23T06:05:00Z',
  answered_at: null,
  bot: { handle: 'release', session_id: BOT_SESSION, name: 'Release lead' },
});

function ChatWithMailChecks() {
  const mailChecks = useMailChecksSource();
  return (
    <MailChecksContext.Provider value={mailChecks}>
      <ChatPage />
    </MailChecksContext.Provider>
  );
}

function placeCaret(editorEl: HTMLElement, caretOffset: number) {
  const walker = document.createTreeWalker(editorEl, NodeFilter.SHOW_TEXT);
  const textNode = walker.nextNode();
  expect(textNode).toBeTruthy();
  const range = document.createRange();
  range.setStart(textNode!, caretOffset);
  range.setEnd(textNode!, caretOffset);
  const sel = window.getSelection();
  sel?.removeAllRanges();
  sel?.addRange(range);
}

describe('ChatPage composer editor stability when mail check data arrive', () => {
  beforeAll(async () => {
    await DeferredMentionEditor.preload();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.eventHandlers = [];
    mocks.intersectionCallbacks = [];
    mocks.composeTarget = null;
    mocks.mailboxEnabled = true;
    setLocalSnapshotPrincipal('local');
    forgetSessionUnacknowledgedSends(BOT_SESSION);
    if (typeof CSS === 'undefined' || !CSS.escape) {
      vi.stubGlobal('CSS', { escape: (s: string) => s });
    }
    Element.prototype.scrollIntoView = vi.fn();
    Range.prototype.getBoundingClientRect = () => new DOMRect();
    Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined), readText: vi.fn().mockResolvedValue('') },
    });
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        private cb: (entries: IntersectionObserverEntry[]) => void;
        constructor(cb: (entries: IntersectionObserverEntry[]) => void) {
          this.cb = cb;
          mocks.intersectionCallbacks.push(cb);
        }
        observe(target: Element) {
          if ((target as HTMLElement).dataset?.mailCheckId) {
            this.cb([{ target, isIntersecting: false } as IntersectionObserverEntry]);
          }
        }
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

    mocks.api.connectWorkbenchEvents.mockImplementation((handlers: WorkbenchEventHandlers) => {
      mocks.eventHandlers.push(handlers);
      return () => {};
    });
    mocks.api.getCachedSessionDraft.mockReturnValue(null);
    mocks.api.getMailChecks.mockResolvedValue({ checks: [] });
    mocks.api.getSession.mockResolvedValue(makeSession());
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [], live: null });
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session: makeSession(),
      capabilities: { can_chat: true },
      agents: defaultAgents,
      default_agent_name: 'vibey',
      config: { ui: { show_agent_activity: false } },
      messages: [makeMsg()],
      queued: [],
      next_after_id: null,
      next_before_id: null,
      draft: { text: '', updated_at: null },
      turn_state: idleTurnState,
      unread_count: 0,
      first_unread_message_id: null,
    });
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({});
    mocks.api.listSessionMessages.mockResolvedValue({ messages: [makeMsg()], next_before_id: null, next_after_id: null });
    mocks.api.listSessionQueue.mockResolvedValue({ queue: [] });
    mocks.api.markSessionRead.mockResolvedValue({ ok: true });
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
    mocks.api.onSessionArchived.mockReturnValue(() => {});
    mocks.api.probeShowPageAccess.mockResolvedValue({ ok: false });
    mocks.api.reconcileSessionDraftAfterSend.mockResolvedValue(undefined);
    mocks.api.recoverSessionDraftAfterRejectedSend.mockResolvedValue(undefined);
    mocks.api.setSessionDraft.mockResolvedValue(undefined);
    mocks.inbox.markRead.mockResolvedValue(true);
    mocks.apiFetch.mockResolvedValue(new Response(JSON.stringify({ available: false }), { status: 200 }));
  });

  afterEach(() => {
    forgetSessionUnacknowledgedSends(BOT_SESSION);
    cleanup();
  });

  it('keeps the exact same editor element, text, focus, and caret when a mail check and its composer bar arrive', async () => {
    render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatWithMailChecks />} />
        </Routes>
      </MemoryRouter>,
    );

    await screen.findByText('Waiting for your confirmation.');
    const editorEl = await waitFor(() => {
      const node = document.querySelector<HTMLElement>('[contenteditable="true"]');
      expect(node).not.toBeNull();
      expect(mocks.composeTarget).not.toBeNull();
      return node!;
    });

    // Insert real text into Lexical via the compose target (jsdom does not synthesize
    // native contenteditable text input), then focus and set caret mid-text.
    act(() => {
      expect(mocks.composeTarget!.appendLine('draft in progress')).toBe(true);
    });
    await waitFor(() => expect(editorEl.textContent).toContain('draft in progress'));
    act(() => {
      editorEl.focus();
      placeCaret(editorEl, 5);
    });
    const textBefore = editorEl.textContent;
    const caretBefore = window.getSelection()?.anchorOffset;
    expect(caretBefore).toBe(5);
    expect(document.activeElement).toBe(editorEl);

    // Mail check card arrives live and mounts both the in-transcript card and the composer bar.
    mocks.api.getMailChecks.mockResolvedValueOnce({ checks: [makeCheck()] });
    act(() => {
      for (const h of mocks.eventHandlers) h.onMailChecksUpdated?.();
    });

    await screen.findByText(/harbor\.avibe\.email/);
    await screen.findByText(/mailCheck\.floatPendingOne/);

    const editorAfter = document.querySelector<HTMLElement>('[contenteditable="true"]');
    expect(editorAfter).toBe(editorEl);
    expect(editorAfter?.textContent).toBe(textBefore);
    expect(document.activeElement).toBe(editorEl);
    expect(window.getSelection()?.anchorOffset).toBe(caretBefore);
  });

  it('keeps the editor untouched and makes zero mail-check reads when the mailbox flag is missing', async () => {
    mocks.mailboxEnabled = undefined;
    render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatWithMailChecks />} />
        </Routes>
      </MemoryRouter>,
    );

    await screen.findByText('Waiting for your confirmation.');
    const editorEl = await waitFor(() => {
      const node = document.querySelector<HTMLElement>('[contenteditable="true"]');
      expect(node).not.toBeNull();
      expect(mocks.composeTarget).not.toBeNull();
      return node!;
    });

    act(() => {
      expect(mocks.composeTarget!.appendLine('typing with flag off')).toBe(true);
    });
    await waitFor(() => expect(editorEl.textContent).toContain('typing with flag off'));
    act(() => {
      editorEl.focus();
      placeCaret(editorEl, 6);
    });
    expect(mocks.api.getMailChecks).not.toHaveBeenCalled();
    expect(screen.queryByText(/harbor\.avibe\.email/)).toBeNull();
    expect(document.querySelector<HTMLElement>('[contenteditable="true"]')).toBe(editorEl);
    expect(editorEl.textContent).toContain('typing with flag off');
    expect(document.activeElement).toBe(editorEl);
    expect(window.getSelection()?.anchorOffset).toBe(6);
  });
});
