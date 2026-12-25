/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type { SessionRuntimeState, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import type { Bot } from '../../lib/bots';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';

// A topic with a partner (`visibility: 'topic'`): the partner answers here and works in its
// own main chat. So the page offers what writing to it needs, and nothing that acts on a
// run this chat does not have.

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
    waitForAgentActivityConfigMutations: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    recoverSessionDraftAfterRejectedSend: vi.fn(),
    sendQueuedNow: vi.fn(),
    reconcileSessionDraftAfterSend: vi.fn(),
    convergeSessionArchived: vi.fn(),
    cacheSessionDraft: vi.fn(),
    setSessionDraft: vi.fn(),
  },
  apiFetch: vi.fn(),
  dropDisabled: undefined as boolean | undefined,
  insertTarget: undefined as unknown,
  canManageBots: true,
  partnerStatus: {} as Record<string, 'running' | 'idle'>,
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  composerMounts: 0,
  routePicker: null as null | { onChange: (changes: Record<string, unknown>) => void },
  events: null as null | {
    onConnected: () => void;
    onMessageNew: (message: WorkbenchMessage) => void;
    onMessageUpdated: (message: WorkbenchMessage) => void;
    onQueueUpdated: (data: { session_id: string }) => void;
    onSessionStatus: (data: { session_id: string; agent_status: string }) => void;
  },
  composer: null as ComposerProps | null,
  bot: null as Bot | null,
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn() },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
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
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities }),
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: (target: unknown) => { mocks.insertTarget = target; },
}));

vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));

vi.mock('../../context/BotsContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/BotsContext')>();
  return {
    ...actual,
    useBots: () => ({
      ...actual.useBots(),
      enabled: true,
      loaded: true,
      listed: true,
      canManage: mocks.canManageBots,
      statusBySession: mocks.partnerStatus,
      bots: mocks.bot ? [mocks.bot] : [],
      displayName: (one: Bot) => one.display_name,
      botForHandle: (handle: string | null | undefined) => (mocks.bot && handle === mocks.bot.handle ? mocks.bot : undefined),
      botForSession: (id: string | null | undefined) => (mocks.bot && id === mocks.bot.session_id ? mocks.bot : undefined),
    }),
  };
});

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => false,
  useIsDesktop: () => false,
}));

vi.mock('../../lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../../lib/useFileDrop', () => ({
  useFileDrop: (_drop: unknown, options: { disabled: boolean }) => { mocks.dropDisabled = options.disabled; return { dragging: false, handlers: {} }; },
}));

vi.mock('../../lib/usePendingVaultRequests', () => ({
  usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn() }),
}));

// The session actions menu lists what the page says is writable.
vi.mock('./useSessionActions', () => ({
  useSessionActions: () => ({
    actions: [],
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
  const { useState } = await import('react');
  return {
    Composer: (props: ComposerProps) => {
      mocks.composer = props;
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
          <textarea aria-label="draft" />
          {props.actions}
        </div>
      );
    },
  };
});

import { ChatPage } from './ChatPage';

const TOPIC = 'topk7m2x9qf4c';
const cso = {
  handle: 'cso', display_name: 'Security', avatar: null, role: '', agent_name: 'cso', session_id: 'ses_cso',
  builtin: false, hide_details: false,
} as Bot;
const state = (foreground: 'running' | 'idle'): SessionRuntimeState => ({
  in_flight: foreground === 'running',
  foreground,
  native_turn_started: foreground === 'running',
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
} as SessionRuntimeState);
const message = (id: string, session: string, fields: Partial<WorkbenchMessage>) => ({
  id, scope_id: null, session_id: session, platform: 'avibe', author: 'agent', type: 'result', source: 'agent',
  author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null,
  text: '', content: {}, metadata: {}, created_at: '2026-12-25T01:00:00Z', updated_at: '2026-12-25T01:00:00Z',
  delivered_at: '2026-12-25T01:00:00Z', read_at: null, ...fields,
} as WorkbenchMessage);

const mount = (session: Partial<WorkbenchSession> & { id: string }, messages: WorkbenchMessage[], foreground: 'running' | 'idle' = 'idle') => {
  const row = {
    title: 'Audit', status: 'active', project_id: null, agent_name: null, agent_backend: null, pinned: false, metadata: {}, ...session,
  } as WorkbenchSession;
  mocks.api.getSessionBootstrap.mockResolvedValue({
    session: row,
    capabilities: { can_chat: true },
    agents: [{ id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief],
    default_agent_name: 'vibey',
    config: { ui: {} },
    messages,
    next_after_id: null,
    next_before_id: null,
    turn_state: state(foreground),
    queued: [],
    draft: { text: '', updated_at: null },
  });
  mocks.api.getTurnState.mockResolvedValue(state(foreground));
  return render(
    <MemoryRouter initialEntries={[`/chat/${session.id}`]}>
      <Routes>
        <Route path="/chat/:sessionId" element={<ChatPage />} />
      </Routes>
    </MemoryRouter>,
  );
};
const topic = { id: TOPIC, visibility: 'topic' as const, partner: 'cso' };

beforeEach(() => {
  for (const name of ['ResizeObserver', 'IntersectionObserver']) {
    vi.stubGlobal(name, class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  }
  vi.clearAllMocks();
  mocks.composer = null;
  mocks.bot = cso;
  setLocalSnapshotPrincipal('local');
  mocks.inbox = { unreadBySession: {}, markRead: vi.fn(async () => true) };
  mocks.api.connectWorkbenchEvents.mockImplementation((events) => {
    mocks.events = events;
    return () => {};
  });
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getSession.mockReturnValue(new Promise(() => {}));
  mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
  mocks.api.getWorkbenchPrefs.mockResolvedValue({});
  mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
  mocks.api.listSessionMessages.mockReturnValue(new Promise(() => {}));
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.probeShowPageAccess.mockReturnValue(new Promise(() => {}));
  mocks.apiFetch.mockReturnValue(new Promise(() => {}));
});

afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  mocks.bot = null;
  mocks.canManageBots = true;
  mocks.partnerStatus = {};
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

const openMenu = () => fireEvent.click(screen.getAllByRole('button', { name: 'workbench.sessionActions' })[0]);

describe('a topic with a partner', () => {
  it('stops the partner from its menu while it works, here or in another room', async () => {
    mocks.partnerStatus = { ses_cso: 'running' };
    mocks.api.cancelSession.mockResolvedValue({ ok: true });
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    openMenu();
    const entries = [...screen.getByText('chat.stopNow').closest('[role="group"]')!.querySelectorAll('button')];
    expect(entries.map((entry) => entry.textContent)).toEqual([expect.stringContaining('chat.find.menuAction'), 'chat.stopNow']);
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'chat.stopNow' })); });
    // The partner's own Session, which is the one that works.
    expect(mocks.api.cancelSession).toHaveBeenCalledExactlyOnceWith('ses_cso');
    // The menu closes: there was no question to answer.
    expect(screen.queryByText('chat.stopNow')).toBeNull();
  });

  it('has no 急停 while the partner rests, nor for somebody who does not manage it', async () => {
    mocks.partnerStatus = { ses_cso: 'idle' };
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    openMenu();
    expect(screen.queryByText('chat.stopNow')).toBeNull();
    cleanup();

    mocks.canManageBots = false;
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    await screen.findByText('I looked.');
    openMenu();
    expect(screen.queryByText('chat.stopNow')).toBeNull();
  });

  it('names the partner, and offers no Agent to choose, also while it works', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    await screen.findByText('I looked.');

    expect(screen.getByRole('img', { name: 'Security' })).toBeTruthy();
    expect(mocks.composer).toMatchObject({ busy: true, disabled: false });
    expect(mocks.composer!.voiceTarget).toMatchObject({ name: 'Security' });
    expect(screen.queryByTestId('route-picker')).toBeNull();
    expect(screen.queryByTestId('show-page-launch')).toBeNull();
    // Nothing asks this chat for the browser it does not drive.
    expect(mocks.apiFetch.mock.calls.filter(([url]) => String(url).includes('browser-handovers'))).toEqual([]);
  });

  it('shows what he sends in the transcript at once while the partner works, never in a queue', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    await screen.findByText('I looked.');

    act(() => { void mocks.composer!.onSend('And the old tokens?', [], [], undefined); });
    expect((await screen.findByText('And the old tokens?')).closest('[data-message-id]')).toBeTruthy();
    expect(document.querySelector('[data-queue-batch]')).toBeNull();
    const [url, init] = mocks.apiFetch.mock.calls.find(([address]) => String(address).endsWith('/messages'))!;
    expect(url).toBe(`/api/sessions/${TOPIC}/messages`);
    expect(JSON.parse((init as { body: string }).body).text).toBe('And the old tokens?');
  });

  it('takes a file dropped anywhere on the page, and is no place for a reference to another chat', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    await waitFor(() => expect(mocks.dropDisabled).toBe(false));
    expect(mocks.insertTarget).toBeNull();
  });

  it.each([
    ['bot_unavailable', 'topics.partnerGoneUnsent'],
    ['unknown_bot', 'topics.partnerGoneUnsent'],
    ['unsupported_content', 'chat.compose.sendFailed'],
  ])('says in words, not in the code %s, that nothing was sent', async (code, sentence) => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    mocks.apiFetch.mockResolvedValue(new Response(JSON.stringify({ code }), { status: 409 }));
    await act(async () => { await mocks.composer!.onSend('And the old tokens?', [], [], undefined); });
    expect(await screen.findByText(sentence)).toBeTruthy();
    expect(screen.queryByText(code)).toBeNull();
  });

  it('stands under its title and the name of the partner, the title renames it and the menu stands behind it', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    const header = document.querySelector('[data-chat-header]')!;
    expect([...header.querySelectorAll('button')].map((button) => button.textContent)).toEqual(['', 'AuditSecurity', '', '']);
    fireEvent.click(screen.getByRole('button', { name: /Audit/ }));
    expect((header.querySelector('input') as HTMLInputElement).value).toBe('Audit');
  });

  it('names who is busy while the partner works on it', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    expect(await screen.findByText('bots.conversation.busy')).toBeTruthy();
  });

  describe('a message the partner has not received', () => {
    const mine = (fields: Partial<WorkbenchMessage> = {}) => message('u1', TOPIC, {
      author: 'user', type: 'user', source: 'user', text: 'Can you hear me?', created_at: new Date().toISOString(), ...fields,
    });
    const mark = () => document.querySelector('[data-undelivered]');

    it('says so only when that lasts, and no longer once it is received', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        mount(topic, [mine({ delivery_pending: true })], 'running');
        await screen.findByText('Can you hear me?');
        // The row's own effect starts the wait, a moment after the row stands there.
        await act(async () => undefined);
        expect(mark()).toBeNull();
        act(() => { vi.advanceTimersByTime(5_000); });
        expect(mark()?.textContent).toBe('bots.conversation.undelivered');

        act(() => mocks.events!.onMessageUpdated(mine()));
        expect(mark()).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    });

    it('is not said when the partner had it before this page held the row', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
        await screen.findByText('I looked.');
        act(() => mocks.events!.onMessageUpdated(mine()));
        act(() => mocks.events!.onMessageNew(mine({ delivery_pending: true })));
        await screen.findByText('Can you hear me?');
        await act(async () => { await vi.advanceTimersByTimeAsync(6_000); });
        expect(mark()).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    });
  });

  it('keeps his stopped message, which the partner had not taken, as not sent, to send again or remove', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    mocks.api.listSessionQueue.mockResolvedValue({
      queued: [message('u9', TOPIC, { author: 'user', type: 'user', source: 'user', text: 'Send the list.', unconfirmed: true, unsent: true } as Partial<WorkbenchMessage>)],
    });
    await act(async () => mocks.events!.onQueueUpdated({ session_id: TOPIC }));
    expect(await screen.findByText('Send the list.')).toBeTruthy();
    expect(screen.getByText('chat.queue.unconfirmed.unsent')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.queue.unconfirmed.sendAgain' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.queue.unconfirmed.remove' })).toBeTruthy();
    // It holds nothing back, and is no queue.
    expect(document.querySelector('[data-queue-row]')).toBeNull();
  });

  it('follows the status of the topic, which has no Turn of its own', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(mocks.composer!.busy).toBe(false);
    mocks.api.getTurnState.mockResolvedValue(state('running'));
    act(() => mocks.events!.onSessionStatus({ session_id: 'ses_cso', agent_status: 'running' }));
    act(() => mocks.events!.onSessionStatus({ session_id: TOPIC, agent_status: 'running' }));
    await waitFor(() => expect(mocks.composer!.busy).toBe(true));
  });

  it('rests the sign of work once the partner has spoken, and shows it again with its next step', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    expect(await screen.findByText('bots.conversation.busy')).toBeTruthy();
    const status = (spoken: boolean) => {
      mocks.api.getTurnState.mockResolvedValue({ ...state('running'), spoken });
      return act(async () => mocks.events!.onSessionStatus({ session_id: TOPIC, agent_status: 'running', spoken }));
    };
    await status(true);
    expect(screen.queryByText('bots.conversation.busy')).toBeNull();
    // It is still at work: only the sign rests, and the input says no more that it is busy.
    expect(mocks.composer).toMatchObject({ busy: true, busyPlaceholder: 'bots.conversation.placeholder' });

    await status(false);
    expect(screen.getByText('bots.conversation.busy')).toBeTruthy();
    expect(mocks.composer!.busyPlaceholder).toBe('bots.conversation.working');
  });

  it('keeps the sign of work until the end where the server does not say who has spoken', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })], 'running');
    expect(await screen.findByText('bots.conversation.busy')).toBeTruthy();
    await act(async () => mocks.events!.onSessionStatus({ session_id: TOPIC, agent_status: 'running' }));
    expect(screen.getByText('bots.conversation.busy')).toBeTruthy();
  });

  it('says under his message that the work ended without an answer, until one comes', async () => {
    const asked = (fields: Partial<WorkbenchMessage> = {}) => message('u1', TOPIC, { author: 'user', type: 'user', source: 'user', text: 'Can you hear me?', ...fields });
    mount(topic, [asked()]);
    await screen.findByText('Can you hear me?');
    const mark = () => document.querySelector('[data-unanswered]')?.textContent ?? null;
    expect(mark()).toBeNull();
    act(() => mocks.events!.onMessageUpdated(asked({ unanswered: true })));
    expect(mark()).toBe('chat.endings.unanswered');
    act(() => mocks.events!.onMessageUpdated(asked()));
    expect(mark()).toBeNull();
  });

  it.each([['turn_stopped', 'chat.endings.stopped'], ['turn_failed_at_rest', 'chat.endings.failedAtRest']])('says in one quiet line where the work ended: %s', async (type, words) => {
    mount(topic, [message('m1', TOPIC, { text: 'Let me look first.' }), message('q1', TOPIC, { type, author: 'system', source: 'system', text: null as never, created_at: '2026-12-25T01:00:00Z' })]);
    const line = (await screen.findByText(words)).closest('[data-message-id]')!;
    expect(line.getAttribute('data-message-id')).toBe('q1');
    expect(line.querySelector('time')?.dateTime).toBe('2026-12-25T01:00:00Z');
    expect(line.querySelector('button')).toBeNull();
    // No stand-in for a missing text, and no bubble.
    expect(line.textContent).not.toContain('—');
  });

  it('draws one line, with its time, behind the last of the messages the same end left open', async () => {
    const asked = (id: string, at: string) => message(id, TOPIC, { author: 'user', type: 'user', source: 'user', text: id, unanswered: true, unanswered_at: at });
    mount(topic, [asked('first', '2026-12-25T01:00:00Z'), asked('second', '2026-12-25T01:00:00Z'), asked('third', '2026-12-25T02:00:00Z')]);
    await screen.findByText('third');
    const lines = [...document.querySelectorAll('[data-unanswered]')];
    expect(lines.map((line) => line.querySelector('time')?.dateTime)).toEqual(['2026-12-25T01:00:00Z', '2026-12-25T02:00:00Z']);
    expect(screen.getByText('second').compareDocumentPosition(lines[0]!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText('third').compareDocumentPosition(lines[0]!) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
  });

  it('offers no mention, which a partner could not be sent', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(mocks.composer!.onSearchAgents).toBeUndefined();
    expect(mocks.composer!.onSearchSessions).toBeUndefined();
  });

  it('keeps the answer buttons', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'Shall I?', content: { quick_replies: ['Yes', 'No'] } })]);
    expect(await screen.findByRole('button', { name: 'Yes' })).toBeTruthy();
  });

  it('leaves an ordinary chat as it is', async () => {
    mount({ id: 'sesplain00000', visibility: 'foreground', agent_name: 'vibey', agent_backend: 'vibey' }, [
      message('m1', 'sesplain00000', { text: 'Done.' }),
    ], 'running');
    await screen.findByText('Done.');
    openMenu();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'chat.stopNow' })); });
    expect(mocks.api.cancelSession).toHaveBeenCalledExactlyOnceWith('sesplain00000');
    expect(screen.getByTestId('route-picker')).toBeTruthy();
  });
});
