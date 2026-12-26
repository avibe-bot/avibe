/** @vitest-environment jsdom */
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchSession } from '../../context/ApiContext';
import { BotsContext, type BotsContextValue } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../context/ToastProvider';
import { WorkbenchInboxContext, type InboxState } from '../../context/WorkbenchInboxContext';
import type { Bot } from '../../lib/bots';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';

vi.mock('@/lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/native')>()),
  isNativeShell: () => false,
}));
vi.mock('@/lib/platform', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/platform')>()),
  isIosDevice: () => true,
  isRealMobileSafari: () => true,
  isStandalonePwa: () => false,
}));

import { ChatHeaderBar } from './ChatPage';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const mainBot: Bot = {
  handle: 'main',
  display_name: 'Cheese',
  avatar: { kind: 'mascot' },
  role: 'Main partner',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const securityBot: Bot = {
  handle: 'cso',
  display_name: 'Security Lead',
  avatar: { kind: 'monogram', text: 'B', color: 'coral' },
  role: 'Security review',
  agent_name: 'vibey',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: true,
};

const botSession: WorkbenchSession = {
  id: 'ses_cso',
  scope_id: null,
  project_id: null,
  title: 'Security Lead',
  agent_id: 'agent_cso',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'claude-sonnet-5-5',
  reasoning_effort: 'high',
  status: 'active',
  visibility: 'foreground',
  pinned: false,
  agent_status: 'idle',
  workdir: '/tmp/bot',
  native_session_id: null,
  created_at: '2026-12-04T00:00:00Z',
  updated_at: '2026-12-04T00:00:00Z',
  last_active_at: '2026-12-04T00:00:00Z',
  metadata: {},
};

const botsContextValue: BotsContextValue = {
  canManage: true,
  bots: [mainBot, securityBot],
  listed: true,
  limit: { count: 1, max: 5 },
  statusBySession: {},
  refresh: async () => {},
  botForSession: (sessionId) => [mainBot, securityBot].find((b) => b.session_id === sessionId),
  botByHandle: (handle) => [mainBot, securityBot].find((b) => b.handle === handle),
  displayName: (bot) => bot.display_name || bot.handle,
  role: (bot) => bot.role,
  openProfile: () => {},
  setHideDetails: async () => true,
};

const authValue = {
  remote: false,
  instanceKind: null,
  instanceRole: null,
  capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_chat: true, can_manage_instance: true },
};

const inboxValue: InboxState = {
  inboxSessions: [],
  unreadBySession: { ses_main: 5 },
  unreadLoaded: true,
  totalUnread: 5,
  unreadSessions: 1,
  badgeTotal: 5,
  nextCursor: null,
  feedStatus: 'loaded',
  loading: false,
  loadingMore: false,
  refresh: async () => {},
  loadMore: async () => {},
  markRead: async () => true,
  markAllRead: () => {},
  commitMarkAllRead: () => {},
  activateFeed: () => () => {},
};

function wrap(ui: React.ReactNode) {
  return (
    <MemoryRouter>
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <InstanceAuthorizationContext.Provider value={authValue}>
            <WorkbenchInboxContext.Provider value={inboxValue}>
              <BotsContext.Provider value={botsContextValue}>{ui}</BotsContext.Provider>
            </WorkbenchInboxContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ToastProvider>
      </I18nextProvider>
    </MemoryRouter>
  );
}

beforeEach(() => {
  window.localStorage.clear();
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn((query: string) => ({
      matches: query.includes('max-width'),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    })),
  });
});

afterEach(() => cleanup());

describe('ChatHeaderBar InstallHint responsive rule', () => {
  it('hides the Add to Home Screen pill below sm while keeping the Bot avatar, name, and unread count', async () => {
    render(
      wrap(
        <ChatHeaderBar
          session={botSession}
          agents={[]}
          defaultAgentName="vibey"
          onPatch={() => {}}
          onBack={() => {}}
          showPageMode={false}
          showPageBusy={false}
          onToggleShowPage={() => {}}
          onPrepareShowPageLaunch={() => Promise.resolve(true)}
          annotation={{
            state: { available: true, enabled: false, mode: 'smart' },
            setIframe: () => {},
            handleIframeLoad: () => {},
            handleShortcutKeyDown: () => {},
            enable: () => {},
            disable: () => {},
            setMode: () => {},
          }}
          readOnlyReason={null}
          canOpenShowPage={false}
          canManageShowPage={false}
        />,
      ),
    );

    const pillButton = await waitFor(() =>
      screen.getByRole('button', { name: en.installHint.cta }),
    );
    const header = pillButton.closest('[data-chat-header]');
    expect(header).not.toBeNull();

    // The pill lives inside a responsive wrapper that hides it below `sm` (640px)
    // and exposes it via `sm:contents` on wider mobile-Safari viewports without
    // adding an empty flex gap when InstallHint returns null.
    const responsiveWrapper = pillButton.closest('.hidden.sm\\:contents');
    expect(responsiveWrapper).not.toBeNull();
    expect(header?.contains(responsiveWrapper)).toBe(true);

    // Bot switch (avatar + name + unread count) remains visible and outside the hidden wrapper.
    const botName = screen.getByText('Security Lead');
    expect(responsiveWrapper?.contains(botName)).toBe(false);
    expect(screen.getByText('5')).toBeTruthy();
  });
});
