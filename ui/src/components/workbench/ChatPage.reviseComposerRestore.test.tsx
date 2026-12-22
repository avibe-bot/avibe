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
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { forgetSessionUnacknowledgedSends } from '../../lib/unacknowledgedSends';

// Mounts ChatPage with the REAL Composer (no Composer mock) so restoring an
// unacknowledged draft after a rewrite and pressing Send exercises the full
// Composer.submit -> onDraftChange('') -> onSend sequence and proves the click
// sends the revision held at THAT click.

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
    capabilities: {
      can_chat: true,
      can_manage_instance: false,
      can_use_show_pages: false,
      can_use_system: false,
      can_use_vault_secrets: false,
    },
    readerPrincipal: 'local',
    reviseLatest: true,
    sessionWhiteboard: false,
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

import { ChatPage } from './ChatPage';

const BOT_SESSION = 'ses_pm_real_composer';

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

describe('ChatPage real Composer restored-draft send', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setLocalSnapshotPrincipal('local');
    forgetSessionUnacknowledgedSends(BOT_SESSION);

    mocks.api.connectWorkbenchEvents.mockReturnValue(() => undefined);
    mocks.api.onSessionArchived.mockReturnValue(() => undefined);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({});
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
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
    mocks.api.setSessionDraft.mockResolvedValue(undefined);
    mocks.inbox.markRead.mockResolvedValue(true);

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
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });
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
    vi.unstubAllGlobals();
    forgetSessionUnacknowledgedSends(BOT_SESSION);
    setLocalSnapshotPrincipal(null);
  });

  it('sends a restored unacknowledged draft through the real Composer with the revision held at that click', async () => {
    // Seed an unfinished send kept on the device before reload.
    localStorage.setItem(
      `avibe.unacknowledged-send.v1.${BOT_SESSION}:cli_unfinished`,
      JSON.stringify({
        version: 1,
        sessionId: BOT_SESSION,
        clientId: 'cli_unfinished',
        principal: 'local',
        text: 'Restored draft after rewrite',
        attachments: [],
        sentAt: Date.now() - 10_000,
      }),
    );

    const rev3 = makeMsg('m1', {
      text: 'Rewritten v3 message',
      revision: 3,
      revised_at: '2026-12-22T07:50:00Z',
      seen_revision: 3,
    });
    const session: WorkbenchSession = {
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
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session,
      capabilities: { can_chat: true },
      agents: defaultAgents,
      default_agent_name: 'codex',
      config: { ui: { show_agent_activity: false } },
      messages: [rev3],
      queued: [],
      next_after_id: null,
      next_before_id: null,
      draft: { text: '', updated_at: null },
      turn_state: idleTurnState,
      unread_count: 0,
      first_unread_message_id: null,
    });
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [rev3],
      next_before_id: null,
      next_after_id: null,
    });

    render(
      <MemoryRouter initialEntries={[`/chat/${BOT_SESSION}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    // Wait for the unfinished send to be restored into the REAL Composer.
    await screen.findByText('Rewritten v3 message');
    const sendButton = await waitFor(() => {
      const btn = screen.getByRole('button', { name: 'chat.compose.send' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
      return btn;
    });

    await act(async () => {
      fireEvent.click(sendButton);
    });

    const postCalls = mocks.apiFetch.mock.calls.filter(
      ([url, init]) =>
        (init as { method?: string } | undefined)?.method === 'POST' &&
        String(url).includes('/messages'),
    );
    expect(postCalls).toHaveLength(1);
    const body = JSON.parse((postCalls[0][1] as { body: string }).body) as {
      text: string;
      metadata: Record<string, unknown>;
    };
    expect(body.text).toBe('Restored draft after rewrite');
    expect(body.metadata.held_revision).toEqual({ message_id: 'm1', revision: 3 });
  });
});
