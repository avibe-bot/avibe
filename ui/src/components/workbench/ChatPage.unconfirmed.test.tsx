/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type { SessionRuntimeState, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import type { ComposerProps } from './Composer';
import type { Bot } from '../../lib/bots';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';

// A typed message whose delivery stayed unconfirmed after its Turn ended is kept as one row
// (ui/design: chat/queue-unconfirmed): Send again sends it as a new message and then removes the
// row, Remove drops it, and it is never counted as queued nor sent by Avibe itself.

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
    removeQueuedMessage: vi.fn(),
    reconcileSessionDraftAfterSend: vi.fn(),
    convergeSessionArchived: vi.fn(),
    cacheSessionDraft: vi.fn(),
    setSessionDraft: vi.fn(),
  },
  apiFetch: vi.fn(),
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
  composerMounts: 0,
  sessionActionsWritable: [] as boolean[],
  routePicker: null as null | { onChange: (changes: Record<string, unknown>) => void },
  events: null as null | {
    onConnected: () => void;
    onMessageNew: (message: WorkbenchMessage) => void;
    onMessageUpdated: (message: WorkbenchMessage) => void;
    onQueueUpdated: (data: { session_id: string }) => void;
    onConnected: () => void;
  },
  composer: null as ComposerProps | null,
  bot: {
    handle: 'cso',
    display_name: 'Security',
    avatar: null,
    role: '',
    agent_name: 'cso',
    session_id: 'ses_cso',
    builtin: false,
    hide_details: false,
  } as Bot | null,
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn() },
}));

import enCatalog from '../../i18n/en.json';
import zhCatalog from '../../i18n/zh.json';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, vars?: Record<string, string>) => (vars?.reason ? `${key}:${vars.reason}` : key) }),
}));

vi.mock('../../lib/apiFetch', () => ({
  // The chat also asks whether voice is there (lib/voiceConsent); what is counted here are sends.
  apiFetch: (...args: unknown[]) => (args[0] === '/api/asr/status' ? Promise.reject(new Error('no voice here')) : mocks.apiFetch(...args)),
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
  useRegisterComposerTarget: vi.fn(),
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
      bots: mocks.bot ? [mocks.bot] : [],
      botForSession: (id: string | null | undefined) => (mocks.bot && id === mocks.bot.session_id ? mocks.bot : undefined),
      botForHandle: (handle: string | null | undefined) => (mocks.bot && handle === mocks.bot.handle ? mocks.bot : undefined),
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
  useFileDrop: () => ({ dragging: false, handlers: {} }),
}));

vi.mock('../../lib/usePendingVaultRequests', () => ({
  usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn() }),
}));

// The session actions menu lists what the page says is writable.
vi.mock('./useSessionActions', () => ({
  useSessionActions: ({ writable }: { writable: boolean }) => (mocks.sessionActionsWritable.push(writable), {
    actions: writable ? [{ id: 'pin', group: 'organize', label: 'pin', onSelect: () => {} }] : [],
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
import { describeInRooms, testRoom } from './rooms.testkit';

// An ordinary chat, a partner's main chat, and a topic with it: a message that did not go through is the same in each.
let room = testRoom('ordinary', 'ses_cso');
let SESSION = room.id;
const idle: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};
const row = (id: string, over: Partial<WorkbenchMessage> = {}) => ({
  id, scope_id: null, session_id: SESSION, platform: 'avibe', author: 'user', type: 'user', source: 'user',
  author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null, state: 'queued',
  text: 'also add the concurrency limits', content: {}, metadata: {}, created_at: '2026-11-01T08:00:01Z',
  updated_at: '2026-11-01T08:00:01Z', delivered_at: null, read_at: null, ...over,
} as WorkbenchMessage);
const unconfirmed = (over: Partial<WorkbenchMessage> = {}) => row('u1', { state: 'retired', unconfirmed: true, ...over });
const files = [{ token: 'tok1', name: 'limits.png', mime: 'image/png', size: 12, kind: 'image', url: '/api/media/tok1', width: 4, height: 3 }];

const mount = (queue: WorkbenchMessage[]) => {
  mocks.api.getSessionBootstrap.mockResolvedValue({
    session: { id: SESSION, title: 'Research', status: 'active', agent_name: 'vibey', agent_backend: 'vibey', ...room.fields } as WorkbenchSession,
    capabilities: { can_chat: true },
    agents: [{ id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief],
    default_agent_name: 'vibey',
    config: { ui: {} },
    messages: [],
    next_after_id: null,
    next_before_id: null,
    turn_state: idle,
    queued: queue,
    draft: { text: '', updated_at: null },
  });
  mocks.api.listSessionQueue.mockResolvedValue({ queued: queue });
  return render(
    <MemoryRouter initialEntries={[`/chat/${SESSION}`]}>
      <Routes>
        <Route path="/chat/:sessionId" element={<ChatPage />} />
      </Routes>
    </MemoryRouter>,
  );
};

beforeEach(() => {
  for (const name of ['ResizeObserver', 'IntersectionObserver']) {
    vi.stubGlobal(name, class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  }
  vi.clearAllMocks();
  setLocalSnapshotPrincipal('local');
  mocks.inbox = { unreadBySession: {}, markRead: vi.fn(async () => true) };
  mocks.api.connectWorkbenchEvents.mockImplementation((events) => {
    mocks.events = events;
    return () => {};
  });
  mocks.api.getCachedSessionDraft.mockReturnValue(null);
  mocks.api.getSession.mockReturnValue(new Promise(() => {}));
  mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
  mocks.api.getTurnState.mockResolvedValue(idle);
  mocks.api.getWorkbenchPrefs.mockResolvedValue({});
  mocks.api.listSessionMessages.mockReturnValue(new Promise(() => {}));
  mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  mocks.api.onSessionArchived.mockReturnValue(() => {});
  mocks.api.probeShowPageAccess.mockReturnValue(new Promise(() => {}));
  mocks.api.removeQueuedMessage.mockResolvedValue({ removed: true });
  mocks.apiFetch.mockReturnValue(new Promise(() => {}));
});

afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

const sendsAgain = () => screen.getByRole('button', { name: /chat\.queue\.unconfirmed\.sendAgain/ });

describeInRooms('a steer without a receipt yet', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('is drawn as sending, with nothing to press and no queue strip', async () => {
    mount([row('s1', { state: 'reconciling_steer' })]);

    await screen.findByText('also add the concurrency limits');
    expect(screen.getByText('chat.pendingSend.sending')).toBeTruthy();
    expect(document.querySelector('[data-unconfirmed-row="sending"]')).not.toBeNull();
    expect(screen.queryByRole('button', { name: /chat\.queue\.unconfirmed\.sendAgain/ })).toBeNull();
    expect(document.querySelector('[data-queue-batch]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'chat.queue.sendNow' })).toBeNull();
  });

  it('keeps Send now busy while it is the head of a queue with followers', async () => {
    mount([row('s1', { state: 'reconciling_steer' }), row('q1', { text: 'next step' })]);

    await screen.findByText('next step');
    expect((screen.getByRole('button', { name: 'chat.queue.sendingNow' }) as HTMLButtonElement).disabled).toBe(true);
  });
});

describeInRooms('a message the server refused for certain', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('says that it was not sent, with the reason if there is one, and offers the same two actions', async () => {
    mount([
      unconfirmed({ unsent: true }),
      unconfirmed({ id: 'u2', text: 'and the prices', unsent: true, error: { message: 'Sign in again.' } }),
      unconfirmed({ id: 'u3', text: 'after access ended', unsent: true, unsent_reason: 'sender_access_lost', content: { attachments: files } }),
      unconfirmed({ id: 'u4', text: 'future unknown code', unsent: true, unsent_reason: 'some_future_code' }),
    ]);

    await screen.findByText('after access ended');
    expect(screen.getAllByText('chat.queue.unconfirmed.unsent')).toHaveLength(2);
    expect(screen.getByText('chat.queue.unconfirmed.unsentReason:Sign in again.')).toBeTruthy();
    expect(screen.getByText('chat.queue.unconfirmed.unsentReason:chat.queue.unconfirmed.reasons.sender_access_lost')).toBeTruthy();
    expect(screen.queryByText(/some_future_code/)).toBeNull();
    expect(screen.queryByText('chat.queue.unconfirmed.status')).toBeNull();
    expect(screen.getAllByRole('button', { name: /chat\.queue\.unconfirmed\.sendAgain/ })).toHaveLength(4);
    expect(enCatalog.chat.queue.unconfirmed.unsentReason.replace('{{reason}}', enCatalog.chat.queue.unconfirmed.reasons.sender_access_lost))
      .toBe('Not sent: its sender may no longer write here.');
    expect(zhCatalog.chat.queue.unconfirmed.unsentReason.replace('{{reason}}', zhCatalog.chat.queue.unconfirmed.reasons.sender_access_lost))
      .toBe('没有发出：发的人已经没有权限。');
  });

  it('refreshes an open page when queue.updated carries the room id itself and shows the lost-access reason', async () => {
    mount([row('q1', { text: 'waiting before loss' })]);
    await screen.findByText('waiting before loss');

    mocks.api.listSessionQueue.mockResolvedValue({
      queued: [unconfirmed({ id: 'q1', text: 'waiting before loss', unsent: true, unsent_reason: 'sender_access_lost' })],
    });
    await act(async () => mocks.events?.onQueueUpdated({ session_id: SESSION }));
    await screen.findByText('chat.queue.unconfirmed.unsentReason:chat.queue.unconfirmed.reasons.sender_access_lost');
  });
});

describeInRooms('removing a row the server no longer gives up', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('asks the queue again and shows what the server holds', async () => {
    mount([unconfirmed()]);
    await screen.findByText('also add the concurrency limits');
    mocks.api.removeQueuedMessage.mockResolvedValue({ removed: false });
    await act(async () => screen.getByRole('button', { name: 'chat.queue.unconfirmed.remove' }).click());
    expect(await screen.findByText('also add the concurrency limits')).toBeTruthy();
  });
});

describeInRooms('after the old row was dismissed', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('a queue read that still lists it, landing late, does not bring it back', async () => {
    mocks.apiFetch.mockResolvedValue({ ok: true, status: 202, json: async () => ({ id: 'new1', queued: true, state: 'queued' }) });
    mount([unconfirmed()]);

    await screen.findByText('also add the concurrency limits');
    await act(async () => sendsAgain().click());
    expect(mocks.api.removeQueuedMessage).toHaveBeenCalledWith(SESSION, 'u1', { quiet: true });
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();

    // An older read, begun before the DELETE, answers after it: it still lists the row.
    await act(async () => mocks.events?.onQueueUpdated({ session_id: room.person }));
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    // A later read without it ends the hiding; the row never shows again.
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    await act(async () => mocks.events?.onQueueUpdated({ session_id: room.person }));
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
  });
});

describeInRooms('when the server holds the new message but could not confirm its dispatch', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('counts it as accepted: the old row goes and is not offered for a second send', async () => {
    mocks.apiFetch.mockResolvedValue({ ok: false, status: 504, json: async () => ({ dispatch_error: 'dispatch_pending', error: 'timeout' }) });
    mount([unconfirmed()]);

    await screen.findByText('also add the concurrency limits');
    await act(async () => sendsAgain().click());

    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    expect(mocks.api.removeQueuedMessage).toHaveBeenCalledWith(SESSION, 'u1', { quiet: true });
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
  });
});

describeInRooms('when the old row cannot be dismissed after the resend was accepted', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('stays hidden, never offered for a second send', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      mocks.apiFetch.mockResolvedValue({ ok: true, status: 202, json: async () => ({ id: 'new1', queued: true, state: 'queued' }) });
      mocks.api.removeQueuedMessage.mockRejectedValue(new Error('offline'));
      mount([unconfirmed()]);

      await screen.findByText('also add the concurrency limits');
      await act(async () => sendsAgain().click());
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });

      expect(mocks.api.removeQueuedMessage).toHaveBeenCalledTimes(3);
      expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
      expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

// With a partner, Hide details keeps what no person sent out of the strip (ChatPage.botQueue.test).
describeInRooms('what another source sent', ['ordinary'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it("draws another source's steer in the strip, not as the person's sending row", async () => {
    mount([row('h1', { state: 'reconciling_steer', source: 'harness', author: 'harness', type: 'harness', text: 'watch result' })]);

    await screen.findByText('watch result');
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
    expect(screen.queryByText('chat.pendingSend.sending')).toBeNull();
  });
});

describeInRooms('the steer rows and the rest of the page', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('draws a sending row once when the transcript already shows the same message', async () => {
    const meta = { client_message_id: 'c1' };
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session: { id: SESSION, title: 'Research', status: 'active', agent_name: 'vibey', agent_backend: 'vibey', ...room.fields } as WorkbenchSession,
      capabilities: { can_chat: true },
      agents: [{ id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief],
      default_agent_name: 'vibey',
      config: { ui: {} },
      messages: [row('m1', { type: 'user', state: undefined, metadata: meta })],
      next_after_id: null,
      next_before_id: null,
      turn_state: idle,
      queued: [row('s1', { state: 'reconciling_steer', metadata: meta })],
      draft: { text: '', updated_at: null },
    });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [row('s1', { state: 'reconciling_steer', metadata: meta })] });
    render(
      <MemoryRouter initialEntries={[`/chat/${SESSION}`]}>
        <Routes><Route path="/chat/:sessionId" element={<ChatPage />} /></Routes>
      </MemoryRouter>,
    );

    await screen.findByText('also add the concurrency limits');
    expect(screen.getAllByText('also add the concurrency limits')).toHaveLength(1);
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
  });
});

describeInRooms('an unconfirmed typed message', ['ordinary', 'main', 'topic'], 'ses_cso', (entered) => {
  room = entered;
  SESSION = entered.id;
}, () => {
  it('is one row with its words, the status and two actions, apart from the queue', async () => {
    mount([unconfirmed({ content: { attachments: files } })]);

    await screen.findByText('also add the concurrency limits');
    expect(screen.getByText('chat.queue.unconfirmed.status')).toBeTruthy();
    expect(sendsAgain()).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.queue.unconfirmed.remove' })).toBeTruthy();
    // It holds nothing back, so the queue strip (its header and Send now) is not drawn for it.
    expect(document.querySelector('[data-queue-batch]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'chat.queue.sendNow' })).toBeNull();
  });

  it('leaves the queue proper as it is when a queued message sits beside it', async () => {
    mount([row('q1', { text: 'next step' }), unconfirmed()]);

    await screen.findByText('next step');
    expect(screen.getByText('also add the concurrency limits')).toBeTruthy();
    expect(document.querySelectorAll('[data-queue-row]').length).toBe(1);
    expect(document.querySelectorAll('[data-unconfirmed-row]').length).toBe(1);
  });

  it('is removed without a confirm and nothing is sent', async () => {
    mount([unconfirmed()]);

    await screen.findByText('also add the concurrency limits');
    await act(async () => screen.getByRole('button', { name: 'chat.queue.unconfirmed.remove' }).click());

    expect(mocks.api.removeQueuedMessage).toHaveBeenCalledWith(SESSION, 'u1');
    expect(mocks.apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByText('also add the concurrency limits')).toBeNull();
  });

  it('is sent again as an ordinary new message, with its files, and only then removed', async () => {
    let answer: (value: unknown) => void = () => {};
    mocks.apiFetch.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    mount([unconfirmed({ content: { attachments: files } })]);

    await screen.findByText('also add the concurrency limits');
    await act(async () => sendsAgain().click());

    // The row is gone at once; the server's row stays until the new message is taken.
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
    expect(mocks.api.removeQueuedMessage).not.toHaveBeenCalled();
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    const [url, init] = mocks.apiFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`/api/sessions/${SESSION}/messages`);
    const body = JSON.parse(String(init.body));
    expect(body.text).toBe('also add the concurrency limits');
    expect(body.metadata.client_message_id).toBe('resend:u1');
    // Not the composer's submit: the draft typed there stays.
    expect(body.keep_draft).toBe(true);
    expect(body.content.attachments).toEqual([
      expect.objectContaining({ token: 'tok1', name: 'limits.png', mime: 'image/png', kind: 'image', url: '/api/media/tok1' }),
    ]);

    // A queue read that lands while the send is out (the server still lists the row) does not bring it back.
    await act(async () => mocks.events?.onQueueUpdated({ session_id: room.person }));
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    await act(async () => answer({ ok: true, status: 202, json: async () => ({ id: 'new1', queued: true, state: 'queued' }) }));
    expect(mocks.api.removeQueuedMessage).toHaveBeenCalledWith(SESSION, 'u1', { quiet: true });
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
  });

  it('stays when the new message could not be sent, even when the queue cannot be read', async () => {
    mocks.apiFetch.mockResolvedValue({ ok: false, status: 500, json: async () => ({ error: 'boom' }) });
    mount([unconfirmed()]);

    await screen.findByText('also add the concurrency limits');
    mocks.api.listSessionQueue.mockRejectedValue(new Error('offline'));
    await act(async () => sendsAgain().click());

    expect(mocks.api.removeQueuedMessage).not.toHaveBeenCalled();
    expect(await screen.findByText('also add the concurrency limits')).toBeTruthy();
  });

  it('stays when the session was archived meanwhile (nothing was sent)', async () => {
    mocks.apiFetch.mockResolvedValue({ ok: false, status: 409, json: async () => ({ error: { code: 'session_archived' }, code: 'session_archived' }) });
    mount([unconfirmed()]);

    await screen.findByText('also add the concurrency limits');
    await act(async () => sendsAgain().click());

    expect(mocks.api.removeQueuedMessage).not.toHaveBeenCalled();
  });

  it('is not the queue head: Send now acts on the queued message beside it', async () => {
    mocks.api.sendQueuedNow.mockResolvedValue({ ok: true, status: 'sent' });
    mount([unconfirmed(), row('q1', { text: 'next step' })]);

    await screen.findByText('next step');
    await act(async () => screen.getByRole('button', { name: 'chat.queue.sendNow' }).click());

    expect(mocks.api.sendQueuedNow).toHaveBeenCalledWith(SESSION, 'q1');
  });

  it('uses a stable client_message_id derived from the unsent row across two pages, and a fresh id if a newer row is stopped again', async () => {
    mocks.apiFetch.mockResolvedValue({ ok: true, status: 202, json: async () => ({ id: 'u2', queued: true, state: 'queued' }) });
    const rowOne = unconfirmed({ id: 'dlv_stop_1', unsent: true, text: '「quote」 check this', content: { attachments: files } });

    // Page A presses Send again on dlv_stop_1.
    const pageA = mount([rowOne]);
    await screen.findByText('「quote」 check this');
    await act(async () => sendsAgain().click());
    const bodyA = JSON.parse(String((mocks.apiFetch.mock.calls[0] as [string, RequestInit])[1].body));
    pageA.unmount();

    // Page B (opened before dismissal) also presses Send again on the same dlv_stop_1 row.
    const pageB = mount([rowOne]);
    await screen.findByText('「quote」 check this');
    await act(async () => sendsAgain().click());
    const bodyB = JSON.parse(String((mocks.apiFetch.mock.calls[1] as [string, RequestInit])[1].body));
    pageB.unmount();

    expect(bodyA.metadata.client_message_id).toBe('resend:dlv_stop_1');
    expect(bodyB.metadata.client_message_id).toBe('resend:dlv_stop_1');
    expect(bodyA.text).toBe('「quote」 check this');
    expect(bodyA.content.attachments).toHaveLength(1);

    // If the resend itself becomes a new unsent row (dlv_stop_2), Send again gets a fresh id.
    const rowTwo = unconfirmed({ id: 'dlv_stop_2', unsent: true, text: '「quote」 check this' });
    mount([rowTwo]);
    await screen.findByText('「quote」 check this');
    await act(async () => sendsAgain().click());
    const bodySecond = JSON.parse(String((mocks.apiFetch.mock.calls[2] as [string, RequestInit])[1].body));
    expect(bodySecond.metadata.client_message_id).toBe('resend:dlv_stop_2');
  });

  it('dismisses a stale unsent row cleanly when another page already resent it and that resend retired', async () => {
    mocks.apiFetch.mockResolvedValue({
      ok: false,
      status: 409,
      json: async () => ({ id: 'dlv_stop_2', state: 'retired', duplicate: true, dispatch_error: 'dispatch_failed' }),
    });
    mount([unconfirmed({ id: 'dlv_stop_1', unsent: true })]);

    await screen.findByText('also add the concurrency limits');
    await act(async () => sendsAgain().click());

    expect(mocks.api.removeQueuedMessage).toHaveBeenCalledWith(SESSION, 'dlv_stop_1', { quiet: true });
    expect(document.querySelector('[data-unconfirmed-row]')).toBeNull();
  });

  it('deduplicates two live pages pressing Send again into one message and one bubble per page, while hand-typed words afterwards get a fresh id', async () => {
    const rowOne = unconfirmed({
      id: 'dlv_stop_1',
      unsent: true,
      text: '「quote」 check this',
      metadata: { client_message_id: 'orig-c1' },
      content: { attachments: files },
    });
    const byClientId = new Map<string, WorkbenchMessage>();
    let createdMessages = 0;
    const listeners: Array<NonNullable<typeof mocks.events>> = [];
    mocks.api.connectWorkbenchEvents.mockImplementation((events) => {
      listeners.push(events);
      return () => {};
    });
    mocks.apiFetch.mockImplementation(async (_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? '{}'));
      const cid = String(body.metadata?.client_message_id ?? '');
      const existing = byClientId.get(cid);
      if (existing) {
        return { ok: true, status: 200, json: async () => ({ ...existing, duplicate: true }) };
      }
      createdMessages += 1;
      const created = row(`msg_created_${createdMessages}`, {
        type: 'user',
        state: undefined,
        text: body.text,
        content: body.content ?? {},
        metadata: body.metadata,
      });
      byClientId.set(cid, created);
      return { ok: true, status: 200, json: async () => created };
    });

    const pageA = mount([rowOne]);
    const pageB = mount([rowOne]);
    await within(pageA.container).findByText('「quote」 check this');
    await within(pageB.container).findByText('「quote」 check this');

    // Page A presses Send again first; Page B also observes the broadcast message before pressing.
    await act(async () => {
      within(pageA.container).getByRole('button', { name: /chat\.queue\.unconfirmed\.sendAgain/ }).click();
    });
    const sentRow = byClientId.get('resend:dlv_stop_1');
    expect(sentRow).toBeTruthy();
    await act(async () => {
      for (const listener of listeners) listener.onMessageNew(sentRow!);
    });

    // Page B presses Send again on its still-open copy of dlv_stop_1.
    await act(async () => {
      within(pageB.container).getByRole('button', { name: /chat\.queue\.unconfirmed\.sendAgain/ }).click();
    });

    expect(createdMessages).toBe(1);
    const postedA = JSON.parse(String((mocks.apiFetch.mock.calls[0] as [string, RequestInit])[1].body));
    const postedB = JSON.parse(String((mocks.apiFetch.mock.calls[1] as [string, RequestInit])[1].body));
    expect(postedA.metadata.client_message_id).toBe('resend:dlv_stop_1');
    expect(postedB.metadata.client_message_id).toBe('resend:dlv_stop_1');
    expect(postedA.metadata.client_message_id).not.toBe(rowOne.id);
    expect(postedA.metadata.client_message_id).not.toBe('orig-c1');
    expect(pageA.container.querySelector('[data-unconfirmed-row]')).toBeNull();
    expect(pageB.container.querySelector('[data-unconfirmed-row]')).toBeNull();
    expect(within(pageA.container).getAllByText('「quote」 check this')).toHaveLength(1);
    expect(within(pageB.container).getAllByText('「quote」 check this')).toHaveLength(1);

    // Typing the exact same words by hand afterwards still gets a fresh client_message_id of its own.
    await act(async () => {
      await mocks.composer?.onSend('「quote」 check this', [], [], undefined);
    });
    const postedManual = JSON.parse(String((mocks.apiFetch.mock.calls[2] as [string, RequestInit])[1].body));
    expect(postedManual.metadata.client_message_id).toBeTruthy();
    expect(postedManual.metadata.client_message_id).not.toBe('resend:dlv_stop_1');
    expect(postedManual.metadata.client_message_id).not.toBe('orig-c1');
    expect(createdMessages).toBe(2);
  });
});
