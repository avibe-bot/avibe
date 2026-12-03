/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchSession } from '../../context/ApiContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastContext } from '../../context/ToastContext';
import { WorkbenchInboxContext, type InboxState } from '../../context/WorkbenchInboxContext';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import type { Bot } from '../../lib/bots';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { ChatHeaderBar } from './ChatPage';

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
  reply_while_working: false,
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

const ordinarySession: WorkbenchSession = {
  ...botSession,
  id: 'sesabc123456',
  title: 'Ordinary chat',
  agent_id: 'agent_vibey',
  agent_name: 'vibey',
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

function mountHeader({
  session,
  bot = makeBot(),
  setReplyWhileWorking = vi.fn(async () => true),
  showToast = vi.fn(),
}: {
  session: WorkbenchSession;
  bot?: Bot;
  setReplyWhileWorking?: BotsState['setReplyWhileWorking'];
  showToast?: (message: string, type?: 'success' | 'error' | 'warning' | 'info') => void;
}) {
  const botsState: BotsState = {
    enabled: true,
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
    setReplyWhileWorking,
    openProfile: () => undefined,
    profileRequest: null,
    closeProfile: () => undefined,
  };
  return render(
    <MemoryRouter>
      <I18nextProvider i18n={i18n}>
        <ToastContext.Provider value={{ showToast }}>
          <InstanceAuthorizationContext.Provider value={authValue}>
            <WorkbenchInboxContext.Provider value={inboxValue}>
              <BotsContext.Provider value={botsState}>
                <ChatHeaderBar {...headerProps} session={session} onOpenFind={() => {}} />
              </BotsContext.Provider>
            </WorkbenchInboxContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ToastContext.Provider>
      </I18nextProvider>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  await i18n.changeLanguage('en');
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('Bot conversation Reply while working switch', () => {
  it('shows beside Hide details in a Bot conversation, defaults off, toggles via setReplyWhileWorking, and toasts on failure', async () => {
    const setReplyWhileWorking = vi.fn(async () => false);
    const showToast = vi.fn();
    mountHeader({ session: botSession, bot: makeBot({ reply_while_working: false }), setReplyWhileWorking, showToast });

    fireEvent.click(screen.getAllByRole('button', { name: 'Session actions' })[0]);
    const switches = screen.getAllByRole('switch');
    expect(switches.map((el) => el.textContent)).toEqual(['Hide details', 'Reply while working']);
    expect(switches[1].getAttribute('aria-checked')).toBe('false');

    fireEvent.click(switches[1]);
    expect(setReplyWhileWorking).toHaveBeenCalledWith('main', true);
    await waitFor(() => {
      expect(showToast).toHaveBeenCalledWith("Couldn't save Reply while working. Try again.", 'error');
    });
  });

  it('reflects enabled state and localizes the switch label in Chinese', async () => {
    await i18n.changeLanguage('zh');
    const setReplyWhileWorking = vi.fn(async () => true);
    mountHeader({ session: botSession, bot: makeBot({ reply_while_working: true }), setReplyWhileWorking });

    fireEvent.click(screen.getAllByRole('button', { name: '会话操作' })[0]);
    const toggle = screen.getByRole('switch', { name: '中途回复' });
    expect(toggle.getAttribute('aria-checked')).toBe('true');

    fireEvent.click(toggle);
    expect(setReplyWhileWorking).toHaveBeenCalledWith('main', false);
  });

  it('is never shown for an ordinary Session', () => {
    mountHeader({ session: ordinarySession });

    fireEvent.click(screen.getAllByRole('button', { name: 'Session actions' })[0]);
    expect(screen.queryByRole('switch', { name: 'Reply while working' })).toBeNull();
    expect(screen.queryByRole('switch', { name: 'Hide details' })).toBeNull();
  });
});
