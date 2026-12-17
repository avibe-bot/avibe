/** @vitest-environment jsdom */
// Historic conversations written while the retired mid-Turn `reply` tool existed
// contain both stored `result` rows (metadata.output_id starting "reply:") and
// `tool_call` activity rows for `reply`. Both must keep rendering as ordinary rows
// without errors and without the retired mid-task reply bubble label.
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
import type { Bot } from '../../lib/bots';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { ActivityChip } from './AgentActivityGroup';
import { Transcript } from './ChatPage';

// Isolate both native and fallback clipboard paths at their shared entry point.
vi.mock('../../lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/utils')>(),
  copyTextToClipboard: vi.fn(async () => true),
}));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const mainBot: Bot = {
  handle: 'main',
  display_name: '',
  avatar: { kind: 'mascot' },
  role: 'Main partner',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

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

function wrap(ui: React.ReactNode) {
  const botsState: BotsState = {
    enabled: true,
    canManage: true,
    bots: [mainBot],
    loaded: true,
    listed: true,
    mainBot,
    limit: { count: 0, max: 8 },
    atLimit: false,
    statusBySession: {},
    botForSession: (sessionId) => (sessionId === mainBot.session_id ? mainBot : undefined),
    botForAgent: (name) => (name === mainBot.agent_name ? mainBot : undefined),
    botForHandle: (handle) => (handle === mainBot.handle ? mainBot : undefined),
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

describe('historic rows from the retired mid-Turn reply tool', () => {
  it.each([
    { lng: 'en', retiredLabel: 'mid-task reply' },
    { lng: 'zh', retiredLabel: '中途回复' },
  ])('renders a historic reply: result row as an ordinary Bot bubble without any mid-task tag ($lng)', async ({ lng, retiredLabel }) => {
    await i18n.changeLanguage(lng);
    const historicReplyResult = makeMessage({
      id: 'msg_historic_reply',
      native_message_id: 'agent-output:vibey:reply:resp_1:call_1',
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
        messages={[historicReplyResult, ordinaryFinal]}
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

    const historicRow = container.querySelector('[data-message-id="msg_historic_reply"]')!;
    const finalRow = container.querySelector('[data-message-id="msg_final"]')!;

    expect(historicRow).not.toBeNull();
    expect(historicRow.textContent).toContain('Vibey');
    expect(historicRow.textContent).toContain('Security review passed.');
    expect(historicRow.querySelector('[data-mid-turn-reply-tag]')).toBeNull();
    expect(historicRow.textContent).not.toContain(retiredLabel);

    expect(finalRow.textContent).toContain('The full checklist is ready.');
    expect(finalRow.querySelector('[data-mid-turn-reply-tag]')).toBeNull();
  });

  it('renders a historic reply tool_call activity row as an ordinary tool call without errors', () => {
    const replyText = 'Security review passed.';
    const rows = [
      {
        id: 'historic-reply-call',
        kind: 'tool_call' as const,
        text: `🔧 \`reply\` \`${JSON.stringify({ text: replyText })}\``,
        created_at: '2026-12-03T12:00:00Z',
        status: 'completed' as const,
      },
    ];
    wrap(
      <ActivityChip
        group={{
          id: 'completed-turn',
          anchorMessageId: 'msg_final',
          anchorPosition: 'before',
          open: false,
          status: 'done',
          steps: 1,
          durationMs: 1200,
          rows,
        }}
        expanded
        loading={false}
        onToggleGroup={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );

    const toolButton = screen.getByRole('button', { name: /reply/ });
    expect(toolButton.getAttribute('aria-expanded')).toBe('false');
    expect(toolButton.textContent).toContain('reply');
    expect(toolButton.textContent).toContain(replyText);
    expect(screen.queryByText('Parameters')).toBeNull();

    fireEvent.click(toolButton);
    expect(toolButton.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('Parameters')).toBeTruthy();
    expect(screen.getAllByText(replyText)).toHaveLength(2);
    expect(document.querySelector('[data-mid-turn-reply-tag]')).toBeNull();
  });
});
