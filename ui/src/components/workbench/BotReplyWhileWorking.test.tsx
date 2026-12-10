/** @vitest-environment jsdom */
import { createRef } from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastContext } from '../../context/ToastContext';
import { WindowManagerProvider } from '../../context/WindowManagerProvider';
import { WorkbenchInboxContext, type InboxState } from '../../context/WorkbenchInboxContext';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { isMidTurnReplyMessage } from '../../lib/chatMessageTypes';
import type { Bot } from '../../lib/bots';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { ChatHeaderBar, Transcript } from './ChatPage';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const makeBot = (overrides: Partial<Bot> = {}): Bot => ({
  handle: 'main',
  display_name: '',
  avatar: { kind: 'mascot' },
  role: 'Main partner',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
  ...overrides,
});

const botSession: WorkbenchSession = {
  id: 'ses_main',
  scope_id: null,
  project_id: null,
  title: 'Vibey',
  agent_id: 'agent_main',
  agent_name: 'main',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gpt-6-astra',
  reasoning_effort: 'high',
  status: 'active',
  visibility: 'foreground',
  pinned: false,
  agent_status: 'idle',
  workdir: '/tmp/bot',
  native_session_id: null,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  last_active_at: '2026-12-01T00:00:00Z',
  metadata: {},
};

const headerProps = {
  agents: [],
  defaultAgentName: 'vibey',
  onPatch: () => {},
  onBack: () => {},
  showPageMode: false,
  showPageBusy: false,
  onToggleShowPage: () => {},
  onPrepareShowPageLaunch: () => Promise.resolve(true),
  annotation: {
    state: null,
    setIframe: () => {},
    handleIframeLoad: () => {},
    handleShortcutKeyDown: () => {},
    enable: () => {},
    disable: () => {},
    setMode: () => {},
  },
  readOnlyReason: null,
  canOpenShowPage: false,
  canManageShowPage: false,
};

const authValue = {
  remote: false,
  instanceKind: null,
  instanceRole: null,
  capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_chat: true, can_manage_instance: true, is_instance_owner: true },
};

const inboxValue = {
  inboxSessions: [],
  unreadBySession: {},
  unreadLoaded: true,
  totalUnread: 0,
  unreadSessions: 0,
  unreadByCategory: { bots: 0, sessions: 0 },
  badgeTotal: 0,
  nextCursor: null,
  feedStatus: 'loaded',
  loading: false,
  loadingMore: false,
  activateFeed: () => () => {},
} as unknown as InboxState;

const makeMessage = (overrides: Partial<WorkbenchMessage> = {}): WorkbenchMessage => ({
  id: 'msg_1',
  scope_id: null,
  session_id: 'ses_main',
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text: 'Security review passed.',
  content: {},
  metadata: { author_backend: 'vibey' },
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  delivered_at: '2026-12-01T00:00:00Z',
  read_at: '2026-12-01T00:00:00Z',
  ...overrides,
});

function wrap(ui: React.ReactNode, bot = makeBot()) {
  const botsState: BotsState = {
    enabled: true,
    canManage: true,
    bots: [bot],
    loaded: true,
    listed: true,
    mainBot: bot,
    limit: { count: 0, max: 8 },
    atLimit: false,
    statusBySession: {},
    botForSession: (sessionId) => (sessionId === bot.session_id ? bot : undefined),
    botForAgent: (name) => (name === bot.agent_name ? bot : undefined),
    botForHandle: (handle) => (handle === bot.handle ? bot : undefined),
    displayName: (each) => each.display_name || 'Vibey',
    afterWrite: async () => undefined,
    holdOrder: () => () => undefined,
    setHideDetails: async () => true,
    openProfile: () => undefined,
    profileRequest: null,
    closeProfile: () => undefined,
  };
  return render(
    <MemoryRouter>
      <I18nextProvider i18n={i18n}>
        <ToastContext.Provider value={{ showToast: vi.fn() }}>
          <InstanceAuthorizationContext.Provider value={authValue}>
            <WorkbenchInboxContext.Provider value={inboxValue}>
              <WindowManagerProvider>
                <BotsContext.Provider value={botsState}>{ui}</BotsContext.Provider>
              </WindowManagerProvider>
            </WorkbenchInboxContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ToastContext.Provider>
      </I18nextProvider>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  await i18n.changeLanguage('en');
  if (typeof globalThis.ResizeObserver === 'undefined') {
    vi.stubGlobal('ResizeObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  }
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('Bot conversation menu after moving opt-in to global Experimental settings', () => {
  it('omits any per-Bot Reply while working switch while keeping Hide details and destructive Reset conversation', () => {
    wrap(
      <ChatHeaderBar
        {...headerProps}
        session={botSession}
        onOpenFind={() => {}}
        onResetConversation={() => {}}
      />,
    );

    fireEvent.click(screen.getAllByRole('button', { name: 'Session actions' })[0]);
    const switches = screen.getAllByRole('switch');
    expect(switches.map((el) => el.textContent)).toEqual(['Hide details']);
    expect(screen.queryByRole('switch', { name: /Reply while working|中途回复/ })).toBeNull();
    const resetButton = screen.getByRole('button', { name: 'Reset conversation' });
    expect(resetButton.className.split(/\s+/)).toContain('text-pink-ink');
  });
});

describe('temporary mid-Turn reply marker above Bot bubbles', () => {
  it('matches only stored agent result rows whose metadata.output_id starts with reply:', () => {
    expect(isMidTurnReplyMessage(makeMessage({ metadata: { output_id: 'reply:resp_1:call_1' } }))).toBe(true);
    expect(isMidTurnReplyMessage(makeMessage({ metadata: {} }))).toBe(false);
    expect(isMidTurnReplyMessage(makeMessage({ metadata: { output_id: 'terminal' } }))).toBe(false);
    expect(isMidTurnReplyMessage(makeMessage({ metadata: { output_id: 'content:abc' } }))).toBe(false);
    expect(isMidTurnReplyMessage(makeMessage({ type: 'notify', metadata: { output_id: 'reply:resp_1:call_1' } }))).toBe(false);
    expect(isMidTurnReplyMessage(makeMessage({ author: 'user', type: 'user', metadata: { output_id: 'reply:resp_1:call_1' } }))).toBe(false);
  });

  it.each([
    { lng: 'en', expected: 'mid-task reply' },
    { lng: 'zh', expected: '中途回复' },
  ])('renders the muted tag beside the Bot name above the bubble for stored reply: results ($lng) and omits it on ordinary finals', async ({ lng, expected }) => {
    await i18n.changeLanguage(lng);
    const midTurn = makeMessage({
      id: 'msg_mid',
      text: 'Security review passed.',
      metadata: { author_backend: 'vibey', output_id: 'reply:resp_1:call_1' },
    });
    const ordinaryFinal = makeMessage({
      id: 'msg_final',
      text: 'The full checklist is ready.',
      metadata: { author_backend: 'vibey', output_id: 'terminal' },
    });

    const followingTailRef = createRef<boolean>() as React.MutableRefObject<boolean>;
    followingTailRef.current = true;
    const { container } = wrap(
      <Transcript
        messages={[midTurn, ordinaryFinal]}
        session={botSession}
        agentDisplayName={null}
        working={false}
        hasOlder={false}
        loadingOlder={false}
        onLoadOlder={async () => true}
        needsLatestReload={false}
        onReloadLatest={async () => true}
        jumpTarget={null}
        onJumpHandled={() => {}}
        highlightedId={null}
        messageFontSize={14}
        onQuickReply={() => {}}
        provisionRequestsByMessage={new Map()}
        onVaultRequestResolved={() => {}}
        onQuoteSelection={() => {}}
        onAskInNewSession={() => {}}
        readOnly={false}
        followingTailRef={followingTailRef}
      />,
    );

    const midRow = container.querySelector('[data-message-id="msg_mid"]')!;
    const finalRow = container.querySelector('[data-message-id="msg_final"]')!;

    const tag = midRow.querySelector('[data-mid-turn-reply-tag]');
    expect(tag).not.toBeNull();
    expect(tag?.textContent).toBe(expected);
    // Tag lives in the identity head above the bubble, to the right of the Bot name.
    const head = midRow.querySelector('[data-transcript-head]');
    expect(head?.contains(tag)).toBe(true);
    expect(head?.textContent).toContain('Vibey');
    expect(head!.textContent!.indexOf('Vibey')).toBeLessThan(head!.textContent!.indexOf(expected));

    expect(finalRow.querySelector('[data-mid-turn-reply-tag]')).toBeNull();
    expect(finalRow.textContent).not.toContain(expected);
  });
});
