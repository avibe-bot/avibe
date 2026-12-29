/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { BotsContext, type BotsContextValue } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../context/ToastProvider';
import { WorkbenchInboxContext, type InboxState } from '../../context/WorkbenchInboxContext';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import type { Bot } from '../../lib/bots';
import {
  isBotResetSupported,
  isSafetyRefusalProvenance,
  latestResettableFailureIndex,
  requestResetConversation,
  resetConversationErrorKey,
} from '../../lib/botReset';
import { isConversationResetNotice } from '../../lib/chatMessageTypes';
import zh from '../../i18n/zh.json';
import en from '../../i18n/en.json';
import { modelsApi } from '../settings/models/modelsApi';
import type { TurnProvenance } from '../settings/models/types';
import { ChatHeaderBar, MessageRow } from './ChatPage';
import { FailureResetConversation } from './FailureResetConversation';
import { resetFailureDetailsCache } from './failureDetailsReads';
import { ResetConversationDialog } from './ResetConversationDialog';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const mainBot: Bot = {
  handle: 'main',
  display_name: '奶酪包',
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
  title: '奶酪包',
  agent_id: 'agent_main',
  agent_name: 'main',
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

const botsContextValue: BotsContextValue = {
  canManage: true,
  bots: [mainBot],
  listed: true,
  limit: { count: 0, max: 5 },
  statusBySession: {},
  refresh: async () => {},
  botForSession: (sessionId) => (sessionId === mainBot.session_id ? mainBot : undefined),
  botByHandle: (handle) => (handle === mainBot.handle ? mainBot : undefined),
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
  unreadBySession: {},
  unreadLoaded: true,
  totalUnread: 0,
  unreadSessions: 0,
  badgeTotal: 0,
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

const failureNotice = (turnId = 'turn-refusal-1'): WorkbenchMessage => ({
  id: 'msg-fail-1',
  scope_id: '',
  session_id: 'ses_main',
  platform: 'avibe',
  author: 'agent',
  type: 'notify',
  source: 'agent',
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text: 'The model refused to answer this request due to safety policy.',
  content: {},
  metadata: { event: 'backend_failure', failure_id: `turn:${turnId}`, turn_id: turnId },
  created_at: '2026-12-02T01:30:00Z',
  updated_at: '2026-12-02T01:30:00Z',
  delivered_at: '2026-12-02T01:30:00Z',
  read_at: '2026-12-02T01:30:00Z',
});

const provenanceWith = (terminalError: TurnProvenance['terminal_error']): TurnProvenance => ({
  contract_version: 23,
  turn_id: 'turn-refusal-1',
  ts: '2026-12-02T01:30:00Z',
  agent: 'vibey',
  requested_model_id: 'claude-sonnet-5-5',
  outcome: 'failed_terminal',
  failed_attempts: [],
  served: null,
  canceled_attempt: null,
  terminal_error: terminalError,
  model_supply_state: null,
  blockers: [],
});

beforeEach(async () => {
  await i18n.changeLanguage('en');
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  resetFailureDetailsCache();
});

describe('bot reset eligibility and menu visibility', () => {
  it('supports reset only for a Bot permanent Session on a supported backend', () => {
    const agents = [
      { name: 'main', backend: 'vibey' },
      { name: 'claude-bot', backend: 'claude' },
    ];
    expect(isBotResetSupported(botSession, agents)).toBe(true);
    expect(isBotResetSupported(ordinarySession, agents)).toBe(false);
    expect(isBotResetSupported({ ...botSession, agent_backend: 'claude' }, agents)).toBe(false);
    expect(isBotResetSupported({ ...botSession, agent_backend: null, agent_name: 'claude-bot' }, agents)).toBe(false);
    expect(isBotResetSupported(botSession, agents, new Set(['ses_main']))).toBe(false);
  });

  it('shows Reset conversation in the ··· menu only for a Bot permanent Session when callback is provided', () => {
    const onReset = vi.fn();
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

    const { rerender } = render(
      wrap(<ChatHeaderBar {...headerProps} session={botSession} onResetConversation={onReset} />),
    );
    fireEvent.click(screen.getAllByRole('button', { name: 'Session actions' })[0]);
    const resetItem = screen.getByRole('button', { name: 'Reset conversation' });
    expect(resetItem.className.split(/\s+/)).toContain('text-pink-ink');
    const resetIcon = resetItem.querySelector('svg');
    expect(resetIcon).not.toBeNull();
    expect(resetIcon?.getAttribute('class') ?? '').not.toContain('text-muted');
    fireEvent.click(resetItem);
    expect(onReset).toHaveBeenCalledTimes(1);

    // Ordinary session: never shows Reset conversation even if callback were passed
    rerender(
      wrap(
        <ChatHeaderBar
          {...headerProps}
          session={ordinarySession}
          onOpenFind={() => {}}
          onResetConversation={onReset}
        />,
      ),
    );
    fireEvent.click(screen.getAllByRole('button', { name: 'Session actions' })[0]);
    expect(screen.queryByRole('button', { name: 'Reset conversation' })).toBeNull();
  });
});

describe('safety refusal error action', () => {
  it('detects explicit refusal/safety error_kind only and never guesses from HTTP 400/403 or text', () => {
    expect(
      isSafetyRefusalProvenance(
        provenanceWith({
          source_id: 'src_1',
          configured_model_id: 'claude-sonnet-5-5',
          channel: 'hub',
          reason: 'backend_error',
          stream_started: null,
          error_kind: 'refusal',
        }),
      ),
    ).toBe(true);
    expect(
      isSafetyRefusalProvenance(
        provenanceWith({
          source_id: 'src_1',
          configured_model_id: 'claude-sonnet-5-5',
          channel: 'hub',
          reason: 'backend_error',
          stream_started: null,
          error_kind: 'safety',
        }),
      ),
    ).toBe(true);
    // Generic 400/403 or safety text without explicit error_kind must NOT match
    expect(
      isSafetyRefusalProvenance(
        provenanceWith({
          source_id: 'src_1',
          configured_model_id: 'claude-sonnet-5-5',
          channel: 'hub',
          reason: 'invalid_parameter',
          stream_started: false,
          http_status: 400,
          upstream_error_code: 'policy_violation',
          upstream_detail: 'Request blocked by safety filter',
        }),
      ),
    ).toBe(false);
    expect(
      isSafetyRefusalProvenance(
        provenanceWith({
          source_id: 'src_1',
          configured_model_id: 'claude-sonnet-5-5',
          channel: 'hub',
          reason: 'backend_error',
          stream_started: null,
          error_kind: 'stalled',
        }),
      ),
    ).toBe(false);
    // Only backend-emitted kinds ('refusal', 'safety') match; unnormalized strings do not
    expect(
      isSafetyRefusalProvenance(
        provenanceWith({
          source_id: 'src_1',
          configured_model_id: 'claude-sonnet-5-5',
          channel: 'hub',
          reason: 'backend_error',
          stream_started: null,
          error_kind: 'content_filter',
        }),
      ),
    ).toBe(false);
  });

  it('gates the reset button to only the latest failed-Turn row (notify or failed final error) when no conversation_reset follows it', () => {
    const userMsg = { type: 'user', author: 'user', source: 'user', metadata: {} };
    const fail1 = failureNotice('turn-1');
    const fail2 = failureNotice('turn-2');
    const errorFinal = {
      ...failureNotice('turn-error-final'),
      type: 'error',
      metadata: { turn_id: 'turn-error-final', error_kind: 'refusal' },
    };
    const resetDivider = {
      type: 'notify',
      author: 'system',
      source: 'system',
      metadata: { event: 'conversation_reset' },
    };

    expect(latestResettableFailureIndex([userMsg])).toBe(-1);
    expect(latestResettableFailureIndex([userMsg, fail1])).toBe(1);
    expect(latestResettableFailureIndex([userMsg, fail1, userMsg, fail2])).toBe(3);
    expect(latestResettableFailureIndex([userMsg, errorFinal])).toBe(1);
    expect(latestResettableFailureIndex([userMsg, fail1, resetDivider])).toBe(-1);
    expect(latestResettableFailureIndex([userMsg, errorFinal, resetDivider])).toBe(-1);
    expect(latestResettableFailureIndex([userMsg, fail1, resetDivider, userMsg, fail2])).toBe(4);
  });

  it('renders the Reset conversation button on a failed final error row when provenance reports refusal', async () => {
    const onReset = vi.fn();
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue(
      provenanceWith({
        source_id: 'src_1',
        configured_model_id: 'claude-sonnet-5-5',
        channel: 'hub',
        reason: 'backend_error',
        stream_started: null,
        error_kind: 'refusal',
      }),
    );
    const failedFinalRow: WorkbenchMessage = {
      ...failureNotice('turn-final-refusal'),
      type: 'error',
      metadata: { turn_id: 'turn-final-refusal', error_kind: 'refusal' },
    };

    render(wrap(<FailureResetConversation message={failedFinalRow} onReset={onReset} />));
    const button = await screen.findByRole('button', { name: 'Reset conversation' });
    fireEvent.click(button);
    expect(onReset).toHaveBeenCalledTimes(1);
  });

  it('renders the Reset conversation button on a failed Turn notice only for an explicit refusal error_kind', async () => {
    const onReset = vi.fn();
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue(
      provenanceWith({
        source_id: 'src_1',
        configured_model_id: 'claude-sonnet-5-5',
        channel: 'hub',
        reason: 'backend_error',
        stream_started: null,
        error_kind: 'safety',
      }),
    );

    render(wrap(<FailureResetConversation message={failureNotice('turn-safety')} onReset={onReset} />));
    const button = await screen.findByRole('button', { name: 'Reset conversation' });
    fireEvent.click(button);
    expect(onReset).toHaveBeenCalledTimes(1);
  });

  it('offers the reset where the row records an unreadable history, without asking for provenance', () => {
    const onReset = vi.fn();
    const provenanceSpy = vi.spyOn(modelsApi, 'getTurnProvenance');
    const row = failureNotice('turn-unreadable');
    const unreadable = { ...row, metadata: { ...row.metadata, error_kind: 'TranscriptError' } };

    render(wrap(<FailureResetConversation message={unreadable} onReset={onReset} />));
    fireEvent.click(screen.getByRole('button', { name: 'Reset conversation' }));
    expect(onReset).toHaveBeenCalledTimes(1);

    cleanup();
    // The line about a topic's message carries no Turn: nothing may be tried again from the main chat.
    render(wrap(<FailureResetConversation message={{ ...unreadable, metadata: { ...unreadable.metadata, turn_id: undefined } }} onReset={onReset} />));
    expect(screen.getByRole('button', { name: 'Reset conversation' })).toBeTruthy();

    cleanup();
    render(wrap(<FailureResetConversation message={unreadable} readOnly onReset={onReset} />));
    expect(screen.queryByRole('button', { name: 'Reset conversation' })).toBeNull();
    expect(provenanceSpy).not.toHaveBeenCalled();
  });

  it('does not render the Reset conversation button or fetch provenance on readOnly or non-manage instances', () => {
    const provenanceSpy = vi.spyOn(modelsApi, 'getTurnProvenance');

    render(wrap(<FailureResetConversation message={failureNotice('turn-ro')} readOnly onReset={() => {}} />));
    expect(screen.queryByRole('button', { name: 'Reset conversation' })).toBeNull();
    expect(provenanceSpy).not.toHaveBeenCalled();

    cleanup();
    const nonManageAuth = {
      ...authValue,
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_chat: true, can_manage_instance: false },
    };
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ToastProvider>
            <InstanceAuthorizationContext.Provider value={nonManageAuth}>
              <FailureResetConversation message={failureNotice('turn-nomng')} onReset={() => {}} />
            </InstanceAuthorizationContext.Provider>
          </ToastProvider>
        </I18nextProvider>
      </MemoryRouter>,
    );
    expect(screen.queryByRole('button', { name: 'Reset conversation' })).toBeNull();
    expect(provenanceSpy).not.toHaveBeenCalled();
  });

  it('does not render the Reset conversation button when error_kind is absent or non-refusal', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue(
      provenanceWith({
        source_id: 'src_1',
        configured_model_id: 'claude-sonnet-5-5',
        channel: 'hub',
        reason: 'invalid_parameter',
        stream_started: false,
        http_status: 403,
        upstream_detail: 'Refused by safety guardrail',
      }),
    );

    render(wrap(<FailureResetConversation message={failureNotice('turn-403')} onReset={() => {}} />));
    await waitFor(() => expect(modelsApi.getTurnProvenance).toHaveBeenCalledWith('turn-403'));
    expect(screen.queryByRole('button', { name: 'Reset conversation' })).toBeNull();
  });
});

describe('ResetConversationDialog and POST /api/sessions/{id}/reset', () => {
  it.each([
    {
      lng: 'zh',
      body: '重置只清空奶酪包这次对话的上下文。长期记忆不会丢，聊天记录也都在，需要时它会自己找回来。',
      withTopics: '重置会清空奶酪包手上的上下文，所有话题里聊过的都算在内。长期记忆不会丢，聊天记录也都在，需要时它会自己找回来。',
      cancel: '取消',
      confirm: '重置',
      close: '关闭',
    },
    {
      lng: 'en',
      body: "A reset only clears 奶酪包's current context. Its long-term memory is kept and the chat history stays; it looks things up from there when it needs to.",
      withTopics: 'Resetting clears what 奶酪包 currently has in mind, including what was said in all its topics. Long-term memory and the messages stay, and it can look them up when needed.',
      cancel: 'Cancel',
      confirm: 'Reset',
      close: 'Close',
    },
  ])('renders exact confirmation copy and buttons ($lng), cancel does nothing, confirm triggers callback', async ({ lng, body, withTopics, cancel, confirm, close }) => {
    await i18n.changeLanguage(lng);
    const onOpenChange = vi.fn();
    const onConfirm = vi.fn();
    const dialog = (topics?: boolean) => wrap(
      <ResetConversationDialog
        open
        onOpenChange={onOpenChange}
        botName="奶酪包"
        topics={topics}
        onConfirm={onConfirm}
      />,
    );
    const { rerender } = render(dialog(true));
    expect(screen.getByText(withTopics)).toBeTruthy();
    rerender(dialog());
    expect(screen.getByText(body)).toBeTruthy();
    expect(screen.getByRole('button', { name: close })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: cancel }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onConfirm).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: confirm }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('blocks double-click and Escape/close while busy', () => {
    const onOpenChange = vi.fn();
    const onConfirm = vi.fn();
    render(
      wrap(
        <ResetConversationDialog
          open
          busy
          onOpenChange={onOpenChange}
          botName="奶酪包"
          onConfirm={onConfirm}
        />,
      ),
    );

    const cancelBtn = screen.getByRole('button', { name: 'Cancel' }) as HTMLButtonElement;
    const resetBtn = screen.getByRole('button', { name: 'Reset' }) as HTMLButtonElement;
    expect(cancelBtn.disabled).toBe(true);
    expect(resetBtn.disabled).toBe(true);
    expect(resetBtn.getAttribute('aria-busy')).toBe('true');

    fireEvent.click(resetBtn);
    fireEvent.click(cancelBtn);
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(onConfirm).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('sends POST /api/sessions/{id}/reset with CSRF header and empty JSON object and parses 200 and failure codes', async () => {
    document.cookie = 'vibe_csrf_token=csrf-test-token; path=/';
    const fetchSpy = vi.spyOn(globalThis, 'fetch');

    fetchSpy.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          ok: true,
          session_id: 'ses_main',
          message_id: 'msg_reset_1',
          reset_at: '2026-12-02T01:40:00Z',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );
    const okResult = await requestResetConversation('ses_main');
    expect(okResult).toEqual({
      ok: true,
      session_id: 'ses_main',
      message_id: 'msg_reset_1',
      reset_at: '2026-12-02T01:40:00Z',
    });
    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/sessions/ses_main/reset',
      expect.objectContaining({
        method: 'POST',
        body: '{}',
      }),
    );
    const firstCallInit = fetchSpy.mock.calls[0]?.[1];
    const sentHeaders = new Headers(firstCallInit?.headers);
    expect(sentHeaders.get('X-Vibe-CSRF-Token')).toBe('csrf-test-token');

    // 401
    fetchSpy.mockResolvedValueOnce(new Response(JSON.stringify({ error: 'unauthorized' }), { status: 401 }));
    const res401 = await requestResetConversation('ses_main');
    expect(res401).toMatchObject({ ok: false, status: 401, reason: 'unauthorized' });
    expect(resetConversationErrorKey('unauthorized')).toBe('bots.conversation.resetError.unauthorized');

    // 403
    fetchSpy.mockResolvedValueOnce(new Response(JSON.stringify({ error: 'forbidden' }), { status: 403 }));
    const res403 = await requestResetConversation('ses_main');
    expect(res403).toMatchObject({ ok: false, status: 403, reason: 'forbidden' });

    // 404
    fetchSpy.mockResolvedValueOnce(new Response(JSON.stringify({ error: 'not_found' }), { status: 404 }));
    const res404 = await requestResetConversation('ses_main');
    expect(res404).toMatchObject({ ok: false, status: 404, reason: 'not_found' });

    // 409 unsupported backend
    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ code: 'session_reset_unsupported_backend' }), { status: 409 }),
    );
    const res409Backend = await requestResetConversation('ses_main');
    expect(res409Backend).toMatchObject({
      ok: false,
      status: 409,
      code: 'session_reset_unsupported_backend',
      reason: 'unsupported',
    });

    // 409 not bot
    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ code: 'session_reset_not_bot' }), { status: 409 }),
    );
    const res409NotBot = await requestResetConversation('ses_main');
    expect(res409NotBot).toMatchObject({
      ok: false,
      status: 409,
      code: 'session_reset_not_bot',
      reason: 'unsupported',
    });

    // 409 session_reset_point_busy -> point_busy (localized, retryable — NOT unsupported)
    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ code: 'session_reset_point_busy' }), { status: 409 }),
    );
    const res409PointBusy = await requestResetConversation('ses_main');
    expect(res409PointBusy).toMatchObject({
      ok: false,
      status: 409,
      code: 'session_reset_point_busy',
      reason: 'point_busy',
    });
    expect(resetConversationErrorKey('point_busy')).toBe('bots.conversation.resetError.pointBusy');
    expect(en.bots.conversation.resetError.pointBusy).toBe(
      'A restore point is being saved or restored. Try again in a moment.',
    );
    expect(zh.bots.conversation.resetError.pointBusy).toBe(
      '正在保存或回到存档点，请稍后再试。',
    );

    // Generic 409 (unknown code) -> failed
    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ code: 'turn_stop_conflict' }), { status: 409 }),
    );
    const res409Generic = await requestResetConversation('ses_main');
    expect(res409Generic).toMatchObject({ ok: false, status: 409, reason: 'failed' });

    // 500 (e.g. stop failed) -> failed
    fetchSpy.mockResolvedValueOnce(new Response(JSON.stringify({ error: 'stop_failed' }), { status: 500 }));
    const res500 = await requestResetConversation('ses_main');
    expect(res500).toMatchObject({ ok: false, status: 500, reason: 'failed' });

    // Network failure
    fetchSpy.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    const resNetwork = await requestResetConversation('ses_main');
    expect(resNetwork).toMatchObject({ ok: false, status: null, reason: 'failed' });
  });
});

describe('conversation reset divider row', () => {
  it.each([
    { lng: 'zh', label: '已重置对话' },
    { lng: 'en', label: 'Conversation reset' },
  ])('renders a quiet separator divider from a notify message with metadata.event=conversation_reset ($lng)', async ({ lng, label }) => {
    await i18n.changeLanguage(lng);
    const dividerMessage: WorkbenchMessage = {
      id: 'msg-reset-divider',
      scope_id: '',
      session_id: 'ses_main',
      platform: 'avibe',
      author: 'system',
      type: 'notify',
      source: 'system',
      author_id: null,
      author_name: null,
      native_message_id: null,
      parent_native_message_id: null,
      text: '',
      content: {},
      metadata: { event: 'conversation_reset' },
      created_at: '2026-12-02T01:40:00Z',
      updated_at: '2026-12-02T01:40:00Z',
      delivered_at: '2026-12-02T01:40:00Z',
      read_at: '2026-12-02T01:40:00Z',
    };
    expect(isConversationResetNotice(dividerMessage)).toBe(true);

    render(wrap(<MessageRow message={dividerMessage} messageFontSize={14} />));
    const separator = screen.getByRole('separator');
    expect(separator).toBeTruthy();
    expect(screen.getByText(label)).toBeTruthy();
    expect(separator.querySelector('time')?.getAttribute('datetime')).toBe('2026-12-02T01:40:00Z');
  });
});
