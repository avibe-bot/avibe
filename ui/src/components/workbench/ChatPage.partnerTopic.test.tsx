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
    removeQueuedMessage: vi.fn(),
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
const topic = { id: TOPIC, visibility: 'topic' as const, partner: 'cso', person_id: 'ses_cso' };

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

    describe('and that he stopped before that', () => {
      const unsent = () => document.querySelector('[data-unsent]');
      const again = () => screen.getByRole('button', { name: 'chat.queue.unconfirmed.sendAgain' });
      const remove = () => screen.getByRole('button', { name: 'chat.queue.unconfirmed.remove' });
      const accepted = (body: Record<string, unknown> = {}) => ({
        ok: true, status: 201, json: async () => ({ ...mine(), id: 'u2', draft_advanced: false, ...body }),
      });

      it('says at once that it did not go out, and nothing goes by itself', async () => {
        mount(topic, [mine({ delivery_pending: true })]);
        await screen.findByText('Can you hear me?');
        act(() => mocks.events!.onMessageUpdated(mine({ unsent: true })));
        expect(unsent()!.textContent).toContain('chat.queue.unconfirmed.unsent');
        expect(mark()).toBeNull();
        expect(mocks.apiFetch.mock.calls.filter(([, init]) => init?.method === 'POST')).toEqual([]);
      });

      it('sends it again under an id of its own, once, and the old one goes', async () => {
        mocks.apiFetch.mockResolvedValue(accepted());
        mocks.api.removeQueuedMessage.mockResolvedValue({ removed: true });
        mount(topic, [mine({ unsent: true })]);
        await screen.findByText('Can you hear me?');
        const button = again();
        await act(async () => { button.click(); button.click(); });
        const posts = mocks.apiFetch.mock.calls.filter(([, init]) => init?.method === 'POST');
        expect(posts).toHaveLength(1);
        expect(JSON.parse(String(posts[0][1].body))).toMatchObject({
          text: 'Can you hear me?', keep_draft: true, metadata: { client_message_id: 'resend:u1' },
        });
        expect(mocks.api.removeQueuedMessage).toHaveBeenCalledExactlyOnceWith(TOPIC, 'u1', { quiet: true });
        expect(unsent()).toBeNull();
        expect(screen.getAllByText('Can you hear me?')).toHaveLength(1);
      });

      it('keeps to the new one when the answer to the send was lost, and tidies the old one away', async () => {
        mocks.apiFetch.mockRejectedValue(new Error('offline'));
        mocks.api.removeQueuedMessage.mockResolvedValue({ removed: true });
        mount(topic, [mine({ unsent: true })]);
        await screen.findByText('Can you hear me?');
        await act(async () => { again().click(); });
        expect(unsent()).toBeTruthy();
        // It was taken all the same: the row says so.
        act(() => mocks.events!.onMessageNew({ ...mine({ metadata: { client_message_id: 'resend:u1' } }), id: 'u2' }));
        expect(unsent()).toBeNull();
        expect(screen.getAllByText('Can you hear me?')).toHaveLength(1);
        await waitFor(() => expect(mocks.api.removeQueuedMessage).toHaveBeenCalledExactlyOnceWith(TOPIC, 'u1', { quiet: true }));
      });

      it('goes when the new one stands here, also if it was known to be unsent before its row was', async () => {
        mocks.api.removeQueuedMessage.mockResolvedValue({ removed: true });
        mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
        await screen.findByText('I looked.');
        act(() => mocks.events!.onMessageUpdated(mine({ unsent: true })));
        act(() => mocks.events!.onMessageNew(mine({ delivery_pending: true })));
        act(() => mocks.events!.onMessageNew({ ...mine({ metadata: { client_message_id: 'resend:u1' } }), id: 'u2' }));
        expect(unsent()).toBeNull();
        expect(screen.getAllByText('Can you hear me?')).toHaveLength(1);
      });

      it('sends a spoken message again as a spoken one', async () => {
        mocks.apiFetch.mockResolvedValue(accepted());
        mocks.api.removeQueuedMessage.mockResolvedValue({ removed: true });
        mount(topic, [mine({ unsent: true, metadata: { input: 'voice' } })]);
        await screen.findByText('Can you hear me?');
        await act(async () => { again().click(); });
        const post = mocks.apiFetch.mock.calls.find(([, init]) => init?.method === 'POST')!;
        expect(JSON.parse(String(post[1].body)).metadata).toMatchObject({ input: 'voice', client_message_id: 'resend:u1' });
      });

      it('says so too when that was known before the row stood here', async () => {
        mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
        await screen.findByText('I looked.');
        act(() => mocks.events!.onMessageUpdated(mine({ unsent: true })));
        act(() => mocks.events!.onMessageNew(mine({ delivery_pending: true })));
        expect(unsent()).toBeTruthy();
      });

      it.each([
        ['on its row', { unsent: true }, false],
        ['before its row stood here', { delivery_pending: true }, true],
      ])('goes out as a new message when he types the same words again, known to be unsent %s', async (_name, fields, early) => {
        mocks.apiFetch.mockRejectedValueOnce(new Error('offline')).mockResolvedValue(accepted());
        mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
        await screen.findByText('I looked.');
        const sent = () => mocks.apiFetch.mock.calls.filter(([, init]) => init?.method === 'POST')
          .map(([, init]) => JSON.parse(String(init.body)).metadata.client_message_id as string);
        await act(async () => { await mocks.composer!.onSend('Can you hear me?', [], [], undefined); });
        const [first] = sent();
        // It had reached the instance, and he stopped before the partner had it.
        if (early) act(() => mocks.events!.onMessageUpdated(mine({ unsent: true, metadata: { client_message_id: first } })));
        act(() => mocks.events!.onMessageNew(mine({ ...fields, metadata: { client_message_id: first } })));
        await act(async () => { await mocks.composer!.onSend('Can you hear me?', [], [], undefined); });
        expect(sent()).toHaveLength(2);
        expect(sent()[1]).not.toBe(first);
      });

      it('stands there again when it is refused once more', async () => {
        mocks.apiFetch.mockResolvedValue({ ok: false, status: 409, json: async () => ({ code: 'bot_unavailable' }) });
        mount(topic, [mine({ unsent: true })]);
        await screen.findByText('Can you hear me?');
        await act(async () => { again().click(); });
        expect(unsent()).toBeTruthy();
        expect(screen.getAllByText('Can you hear me?')).toHaveLength(1);
        expect(mocks.api.removeQueuedMessage).not.toHaveBeenCalled();
      });

      it('takes it away, and shows it again when that is refused', async () => {
        mocks.api.removeQueuedMessage.mockRejectedValueOnce(new Error('409')).mockResolvedValue({ removed: true });
        mount(topic, [mine({ unsent: true })]);
        await screen.findByText('Can you hear me?');
        await act(async () => { remove().click(); });
        expect(unsent()).toBeTruthy();
        await act(async () => { remove().click(); });
        expect(screen.queryByText('Can you hear me?')).toBeNull();
      });

      it('does not come back when another page took it away while this one tried', async () => {
        let refuse!: (error: Error) => void;
        mocks.api.removeQueuedMessage.mockReturnValue(new Promise((_, reject) => { refuse = reject; }));
        mount(topic, [message('m1', TOPIC, { text: 'I looked.' }), mine({ unsent: true })]);
        await screen.findByText('Can you hear me?');
        await act(async () => { remove().click(); });
        act(() => mocks.events!.onMessageUpdated(mine({ removed: true })));
        await act(async () => { refuse(new Error('404')); });
        expect(screen.queryByText('Can you hear me?')).toBeNull();
      });

      it('goes when another page took it away, and no late read brings it back', async () => {
        mount(topic, [message('m1', TOPIC, { text: 'I looked.' }), mine({ unsent: true })]);
        await screen.findByText('Can you hear me?');
        mocks.api.listSessionMessages.mockResolvedValue({
          messages: [message('m1', TOPIC, { text: 'I looked.' }), mine({ unsent: true })], next_after_id: null, next_before_id: null,
        });
        act(() => mocks.events!.onMessageUpdated(mine({ removed: true })));
        expect(screen.queryByText('Can you hear me?')).toBeNull();
        await act(async () => { mocks.events!.onConnected(); });
        expect(screen.getByText('I looked.')).toBeTruthy();
        expect(screen.queryByText('Can you hear me?')).toBeNull();
      });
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

  it('follows the Turn, the queue and the model of the partner, told under the id of its Session', async () => {
    mount(topic, [message('m1', TOPIC, { text: 'I looked.' })]);
    await screen.findByText('I looked.');
    expect(mocks.composer!.busy).toBe(false);
    mocks.api.getTurnState.mockResolvedValue(state('running'));
    act(() => mocks.events!.onTurnStart({ session_id: 'ses_other' }));
    expect(mocks.composer!.busy).toBe(false);
    act(() => mocks.events!.onTurnStart({ session_id: 'ses_cso' }));
    await waitFor(() => expect(mocks.composer!.busy).toBe(true));
    mocks.api.listSessionQueue.mockClear();
    act(() => mocks.events!.onQueueUpdated({ session_id: 'ses_cso' }));
    expect(mocks.api.listSessionQueue).toHaveBeenCalledWith(TOPIC, { cache: false });
    mocks.api.getSession.mockClear();
    act(() => mocks.events!.onSessionActivity({ session_id: 'ses_cso', event: 'updated', title: 'Not this room' } as never));
    await waitFor(() => expect(mocks.api.getSession).toHaveBeenCalled());
    expect(screen.queryByText('Not this room')).toBeNull();
    mocks.api.getTurnState.mockResolvedValue(state('idle'));
    act(() => mocks.events!.onTurnEnd({ session_id: 'ses_cso' } as never));
    await waitFor(() => expect(mocks.composer!.busy).toBe(false));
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
