/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useParams } from 'react-router-dom';
import { Inbox } from 'lucide-react';

import { BotsContext, type BotsState } from '../context/BotsContext';
import { InstanceAuthorizationContext } from '../context/InstanceAuthorizationContext';
import { WorkbenchInboxContext, type InboxState } from '../context/WorkbenchInboxContext';
import type { Bot } from '../lib/bots';
import type { InstanceCapabilities } from '../lib/sessionInfo';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';
import { FINGER_HELD_ATTRIBUTE } from '../lib/fingerHold';
import { ApiError } from '../lib/apiClient/transport';
import { consumeCertainSendRefusal } from '../lib/voiceSendIdentity';
import { noteVoiceStatus } from '../lib/voiceConsent';
import { WorkbenchMobileTabBar } from './WorkbenchMobileTabBar';
import { INERT_TODOS_CONTEXT, TodosContext } from './workbench/todo/TodosContext';
import { TodoStore } from './workbench/todo/todoStore';
import type { TodoItem } from '../lib/apiClient/types';
import { noteAppVoice } from '../lib/appVoice';

const toast = vi.hoisted(() => ({ showToast: vi.fn() }));
const api = vi.hoisted(() => ({ sendSessionMessage: vi.fn(), listSessionMessages: vi.fn() }));
// The hold's own path is useHoldToTalk's test; here the bar hands it what to send and where a tap goes.
const hold = vi.hoisted(() => ({
  options: null as null | {
    send: (text: string, metadata: object) => Promise<boolean>;
    onTap?: () => void;
    onUnsentAway?: (kept: boolean) => void;
    onRingStart?: () => void;
    context?: () => unknown;
    startsAtRecognition?: () => boolean;
  },
  phase: 'idle',
  over: 'home',
  settleFor: null as 'send' | 'edit' | null,
  editText: '',
  progress: 0,
  sendLocked: vi.fn(),
  cancelLocked: vi.fn(),
  editLocked: vi.fn(),
  sendEdited: vi.fn(),
  cancelEdit: vi.fn(),
  startLocked: vi.fn(),
}));
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../context/ApiContext')>()),
  useApi: () => api,
}));
vi.mock('./voice/useHoldToTalk', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./voice/useHoldToTalk')>()),
  useHoldToTalk: (options: NonNullable<typeof hold.options>) => {
    hold.options = options;
    return {
      phase: hold.phase, over: hold.over, settleFor: hold.settleFor, interruptReason: null,
      text: '', stash: '', editText: hold.editText, setEditText: vi.fn(),
      seconds: 0, progress: hold.progress, outcome: null, canUndoCancel: false, geo: null, pointer: 'touch',
      // The hold has answered every pointer press here: it spends the click that follows.
      available: true, holdable: true, canRetry: false,
      bind: { onPointerDown: () => undefined, onClick: (event: { detail: number; preventDefault: () => void }) => { if (event.detail !== 0) event.preventDefault(); } },
      sendInterrupted: () => {}, sendLocked: hold.sendLocked, cancelLocked: hold.cancelLocked,
      editLocked: hold.editLocked, undoCancel: () => {}, sendEdited: hold.sendEdited,
      cancelEdit: hold.cancelEdit, startLocked: hold.startLocked,
      retry: () => {}, discard: () => {}, dismiss: () => {},
    };
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => (values ? `${key}:${JSON.stringify(values)}` : key),
  }),
}));

const main: Bot = {
  handle: 'main',
  display_name: 'Vibey',
  avatar: { kind: 'mascot' },
  role: '',
  agent_name: 'vibey-main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const bots = (overrides: Partial<BotsState>): BotsState => ({
  enabled: true,
  canManage: true,
  bots: [main],
  loaded: true,
  listed: true,
  mainBot: main,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: () => undefined,
  botForAgent: () => undefined,
  botForHandle: () => undefined,
  displayName: (bot) => bot.display_name,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => true,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
  ...overrides,
});

const inbox = (unreadBySession: Record<string, number>) => ({ unreadBySession }) as unknown as InboxState;

const ChatProbe = () => <div data-testid="chat">{useParams().sessionId}</div>;

function barView(
  state: BotsState,
  unread: Record<string, number> = {},
  onNewSession?: () => void,
  barHidden = false,
  capabilities: InstanceCapabilities = capabilitiesFor('owner'),
) {
  return (
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind: null, instanceRole: null, capabilities }}
    >
      <BotsContext.Provider value={state}>
        <WorkbenchInboxContext.Provider value={inbox(unread)}>
          <MemoryRouter initialEntries={['/projects']}>
            <Routes>
              <Route path="/projects" element={<WorkbenchMobileTabBar items={[{ to: '/inbox', label: 'nav.inbox', icon: Inbox }]} barHidden={barHidden} onNewSession={onNewSession} />} />
              <Route path="/chat/:sessionId" element={<ChatProbe />} />
            </Routes>
          </MemoryRouter>
        </WorkbenchInboxContext.Provider>
      </BotsContext.Provider>
    </InstanceAuthorizationContext.Provider>
  );
}

function renderBar(
  state: BotsState,
  unread: Record<string, number> = {},
  onNewSession?: () => void,
  capabilities: InstanceCapabilities = capabilitiesFor('owner'),
) {
  return render(barView(state, unread, onNewSession, false, capabilities));
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  hold.options = null;
  hold.phase = 'idle';
  hold.over = 'home';
  hold.settleFor = null;
  hold.editText = '';
  hold.progress = 0;
});

// ui/design: mobile/workbench-tab/team: for the Owner the middle of the bar is the main
// Bot, with its unread count and running dot; a tap opens its conversation.
describe('WorkbenchMobileTabBar', () => {
  it('puts the main Bot in the middle for the Owner, and a tap opens its conversation', () => {
    const onNewSession = vi.fn();
    renderBar(bots({ statusBySession: { ses_main: 'running' } }), { ses_main: 3 }, onNewSession);

    const center = screen.getByRole('button', { name: 'appShell.openMainBot:{"name":"Vibey"}' });
    expect(center.textContent).toContain('3');
    expect(center.textContent).toContain('Vibey');
    expect(center.querySelector('.animate-ping')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'appShell.newSession' })).toBeNull();
    fireEvent.pointerDown(center, { button: 0, pointerType: 'touch' });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    fireEvent.pointerUp(center, { pointerType: 'touch' });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);

    // A pointer's tap reaches the bar through the hold (inside the release); a keyboard's is a click.
    act(() => hold.options?.onTap?.());
    expect(screen.getByTestId('chat').textContent).toBe('ses_main');
    expect(onNewSession).not.toHaveBeenCalled();
  });

  it('keeps the main Bot there before the Bot list answers, under its default name', () => {
    renderBar(bots({ bots: [], loaded: false, listed: false, mainBot: null }), {}, vi.fn());

    fireEvent.click(screen.getByRole('button', { name: 'appShell.openMainBot:{"name":"bots.mainDefaultName"}' }), { detail: 0 });
    expect(screen.getByTestId('chat').textContent).toBe('ses_main');
  });

  // ui/design: mobile/main-bot-voice/h-sent: what a hold says goes to the main Bot's
  // conversation, marked as spoken, and the reader stays on the page.
  it('sends a held take to the main Bot as a voice message, without leaving the page', async () => {
    api.sendSessionMessage.mockResolvedValue({ id: 'msg-1' });
    renderBar(bots({}), {}, vi.fn());

    await expect(hold.options!.send('Check the release', { input: 'voice' })).resolves.toBe(true);
    expect(api.sendSessionMessage).toHaveBeenCalledWith('ses_main', { text: 'Check the release', metadata: { input: 'voice' } });
    expect(screen.queryByTestId('chat')).toBeNull();
  });

  // In the iOS App a touch on the main Bot opens the microphone like one on the composer, unless
  // the instance says otherwise (`audio_asr.app_hold_main_at_touch`, said by `/api/asr/status`):
  // then the App starts recording there only when it recognises the hold.
  it('lets the instance say that a touch on the main Bot opens no microphone', () => {
    renderBar(bots({}), {}, vi.fn());
    expect(hold.options!.startsAtRecognition!()).toBe(false);
    noteAppVoice({ app_hold: true, app_hold_main_at_touch: false });
    expect(hold.options!.startsAtRecognition!()).toBe(true);
    noteAppVoice({ app_hold: true, app_hold_main_at_touch: true });
    expect(hold.options!.startsAtRecognition!()).toBe(false);
  });

  it("hears a held take in the main Bot's conversation", async () => {
    api.listSessionMessages.mockResolvedValue({
      messages: [
        { author: 'user', type: 'user', text: '帮我订周五的会议室', content: {} },
        { author: 'agent', type: 'result', text: '已订 3 楼 Atlas', content: {} },
      ],
      next_after_id: null,
    });
    renderBar(bots({}), {}, vi.fn());

    await expect(hold.options?.context?.()).resolves.toEqual({ reply: '已订 3 楼 Atlas', userPrevious: '帮我订周五的会议室' });
    expect(api.listSessionMessages).toHaveBeenCalledWith('ses_main', expect.objectContaining({ tail: true, cache: false }));
  });

  it('presses the center in only once a press outlasts the ring delay, so a tap does not flash', () => {
    hold.phase = 'pressing';
    const { rerender } = renderBar(bots({}), {}, vi.fn());
    const center = () => screen.getByRole('button', { name: 'appShell.openMainBot:{"name":"Vibey"}' });
    expect(center().innerHTML).not.toContain('scale-95');
    hold.progress = 0.2;
    rerender(barView(bots({}), {}, vi.fn()));
    expect(center().innerHTML).toContain('scale-95');
  });

  it('ignores a pointer click on the center, which the hold already answered', () => {
    renderBar(bots({}), {}, vi.fn());
    fireEvent.click(screen.getByRole('button', { name: /appShell\.openMainBot/ }), { detail: 1 });
    expect(screen.queryByTestId('chat')).toBeNull();
  });

  // ui/design: mobile/workbench-tab/member: a reader without Bots keeps the new-session ＋.
  it('keeps the new-session ＋ for a reader without Bots', () => {
    const onNewSession = vi.fn();
    renderBar(bots({ enabled: false, bots: [], mainBot: null }), {}, onNewSession);

    expect(screen.queryByRole('button', { name: /appShell\.openMainBot/ })).toBeNull();
    const center = screen.getByRole('button', { name: 'appShell.newSession' });
    expect(center.dataset.testid).toBe('mobile-tab-bar-new-chat');
    fireEvent.click(center);
    expect(onNewSession).toHaveBeenCalledTimes(1);
  });

  it('turns the avatar into Send while locked, hides the tab bar while editing in place, and offers hands-free start for VoiceOver', async () => {
    const { rerender } = renderBar(bots({}), {}, vi.fn());
    fireEvent.click(screen.getByRole('button', { name: 'voice.recordHandsFreeTo:{"name":"Vibey"}' }));
    expect(hold.startLocked).toHaveBeenCalledTimes(1);

    hold.phase = 'locked';
    rerender(barView(bots({}), {}, vi.fn()));
    // Both the Lock-slot Send button in the arc and the tab-bar avatar send while locked.
    const arcSend = await waitFor(() => {
      const button = document.querySelector<HTMLButtonElement>('[data-voice-target="send"]');
      expect(button).toBeTruthy();
      return button!;
    });
    expect(arcSend.getAttribute('aria-label')).toBe('voice.send');
    fireEvent.click(arcSend);
    expect(hold.sendLocked).toHaveBeenCalledTimes(1);

    const nav = document.querySelector('[data-mobile-tab-bar]')!;
    const avatarSend = nav.querySelector<HTMLButtonElement>('button[aria-label="voice.send"]')!;
    expect(avatarSend).toBeTruthy();
    const breathingAvatar = avatarSend.querySelector<HTMLElement>('.voice-avatar-breathe');
    expect(breathingAvatar).not.toBeNull();
    expect(breathingAvatar!.className).toContain('shadow-glow-md-mint');
    expect(breathingAvatar!.className).not.toContain('shadow-glow-xl-mint');
    fireEvent.click(avatarSend, { detail: 0 });
    expect(hold.sendLocked).toHaveBeenCalledTimes(2);
    // Sibling nav tabs are inerted/dimmed while locked so taps and keyboard focus cannot navigate away over the overlay.
    expect(nav.querySelectorAll('[inert]').length).toBeGreaterThanOrEqual(2);

    hold.phase = 'editing';
    hold.editText = 'Tidied avatar draft';
    rerender(barView(bots({}), {}, vi.fn()));
    expect(document.querySelector('[data-mobile-tab-bar]')).toBeNull();
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('Tidied avatar draft');
    fireEvent.click(screen.getByRole('button', { name: 'voice.send' }));
    expect(hold.sendEdited).toHaveBeenCalledTimes(1);

    // Keeping the bar mounted with barHidden (when native keyboard opens) keeps the edit card alive.
    rerender(barView(bots({}), {}, vi.fn(), true));
    expect(document.querySelector('[data-mobile-tab-bar]')).toBeNull();
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('Tidied avatar draft');
  });

  it('reads only: shows the main Bot in the center, tap opens its conversation, and hold does nothing', () => {
    const viewerCaps = capabilitiesFor('viewer');
    const slimMain: Bot = { ...main, role: '', agent_name: '' };
    renderBar(
      bots({ enabled: true, canManage: false, bots: [slimMain], mainBot: slimMain, statusBySession: { ses_main: 'running' } }),
      { ses_main: 2 },
      undefined,
      viewerCaps,
    );

    const center = screen.getByRole('button', { name: 'appShell.openMainBot:{"name":"Vibey"}' });
    expect(center.textContent).toContain('2');
    expect(center.querySelector('.animate-ping')).toBeTruthy();
    // No hold-to-talk hook or hands-free action for a read-only reader.
    expect(hold.options).toBeNull();
    expect(screen.queryByRole('button', { name: /voice\.recordHandsFreeTo/ })).toBeNull();

    // Pressing and releasing without a click does nothing; tapping opens the conversation.
    fireEvent.pointerDown(center, { button: 0, pointerType: 'touch' });
    fireEvent.pointerUp(center, { button: 0, pointerType: 'touch' });
    expect(api.sendSessionMessage).not.toHaveBeenCalled();

    fireEvent.click(center);
    expect(screen.getByTestId('chat').textContent).toBe('ses_main');
  });

  it('says that a spoken message did not go when its card is no longer there', () => {
    renderBar(bots({ enabled: true, canManage: false }), { ses_main: 1 }, vi.fn(), capabilitiesFor('member'));
    toast.showToast.mockReset();
    act(() => hold.options?.onUnsentAway?.(true));
    expect(toast.showToast).toHaveBeenLastCalledWith('voice.interrupted.sendFailed', 'error');
    act(() => hold.options?.onUnsentAway?.(false));
    expect(toast.showToast).toHaveBeenLastCalledWith('chat.queue.sendFailed', 'error');
  });

  it('reads and chats: shows the main Bot in the center with both tap and hold-to-talk enabled', async () => {
    api.sendSessionMessage.mockResolvedValue({ id: 'msg-2' });
    const memberCaps = capabilitiesFor('member');
    renderBar(
      bots({ enabled: true, canManage: false }),
      { ses_main: 1 },
      vi.fn(),
      memberCaps,
    );

    expect(screen.getByRole('button', { name: 'appShell.openMainBot:{"name":"Vibey"}' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'voice.recordHandsFreeTo:{"name":"Vibey"}' })).toBeTruthy();
    expect(hold.options).not.toBeNull();
    await expect(hold.options!.send('Status update', { input: 'voice' })).resolves.toBe(true);
    expect(api.sendSessionMessage).toHaveBeenCalledWith('ses_main', { text: 'Status update', metadata: { input: 'voice' } });
  });

  it('keeps the new-session ＋ for a non-owner chatter when the main Bot is not in the roster', () => {
    const onNewSession = vi.fn();
    renderBar(
      bots({ enabled: true, canManage: false, bots: [], mainBot: null }),
      {},
      onNewSession,
      capabilitiesFor('member'),
    );

    expect(screen.queryByRole('button', { name: /appShell\.openMainBot/ })).toBeNull();
    const center = screen.getByRole('button', { name: 'appShell.newSession' });
    expect(center.dataset.testid).toBe('mobile-tab-bar-new-chat');
    fireEvent.click(center);
    expect(onNewSession).toHaveBeenCalledTimes(1);
  });

  it('replaces the main Bot center button with new-session ＋ when the owner main Bot is unavailable', () => {
    const onNewSession = vi.fn();
    renderBar(
      bots({ mainBotUnavailable: 'main_session_invalid' }),
      { ses_main: 2 },
      onNewSession,
      capabilitiesFor('owner'),
    );

    expect(screen.queryByRole('button', { name: /appShell\.openMainBot/ })).toBeNull();
    expect(hold.options).toBeNull();
    const center = screen.getByRole('button', { name: 'appShell.newSession' });
    expect(center.dataset.testid).toBe('mobile-tab-bar-new-chat');
    fireEvent.click(center);
    expect(onNewSession).toHaveBeenCalledTimes(1);
  });

  it('never attaches held_revision on the phone tab bar even when voice context loads revised messages (whole body as today)', async () => {
    api.sendSessionMessage.mockResolvedValue({ id: 'msg-tab-voice' });
    api.listSessionMessages.mockResolvedValue({
      messages: [
        { id: 'm_rev', author: 'agent', type: 'result', text: 'Rewritten main reply', revision: 2, content: {} },
      ],
      next_after_id: null,
    });
    renderBar(bots({}), {}, vi.fn());

    expect(hold.options?.sendMetadata).toBeUndefined();
    await hold.options?.context?.();
    await expect(hold.options!.send('Quick note', { input: 'voice' })).resolves.toBe(true);
    expect(api.sendSessionMessage).toHaveBeenCalledExactlyOnceWith('ses_main', {
      text: 'Quick note',
      metadata: { input: 'voice' },
    });
  });

  it('prefetches loadVoiceContext once on onRingStart when granted and reuses that promise in context()', async () => {
    noteVoiceStatus({ available: true, consent: 'granted' });
    api.listSessionMessages.mockResolvedValue({
      messages: [
        { id: 'm_1', author: 'agent', type: 'result', text: 'Prefetched reply', content: {} },
      ],
      next_after_id: null,
    });
    renderBar(bots({}), {}, vi.fn());

    expect(api.listSessionMessages).not.toHaveBeenCalled();

    hold.options?.onRingStart?.();
    hold.options?.onRingStart?.();
    expect(api.listSessionMessages).toHaveBeenCalledTimes(1);

    const ctx = await hold.options?.context?.();
    expect(api.listSessionMessages).toHaveBeenCalledTimes(1);
    expect(ctx).toMatchObject({ reply: 'Prefetched reply' });
  });

  it('marks certain send refusals on the main Bot tab while keeping client_message_id on uncertain 503', async () => {
    renderBar(bots({}), {}, vi.fn());

    api.sendSessionMessage.mockRejectedValueOnce(new ApiError('Service Unavailable', 503, null, { error: 'proxy_503' }));
    await expect(
      hold.options!.send('Uncertain center send', { input: 'voice', client_message_id: 'cid-tab-503' }),
    ).resolves.toBe(false);
    expect(consumeCertainSendRefusal('cid-tab-503')).toBe(false);

    api.sendSessionMessage.mockRejectedValueOnce(new ApiError('Conflict', 409, 'bot_unavailable', { code: 'bot_unavailable' }));
    await expect(
      hold.options!.send('Refused center send', { input: 'voice', client_message_id: 'cid-tab-409' }),
    ).resolves.toBe(false);
    expect(consumeCertainSendRefusal('cid-tab-409')).toBe(true);

    api.sendSessionMessage.mockRejectedValueOnce(
      new ApiError('Conflict', 409, null, { state: 'retired', duplicate: true, dispatch_error: 'dispatch_failed' }),
    );
    await expect(
      hold.options!.send('Duplicate retired center send', { input: 'voice', client_message_id: 'cid-tab-409-dup' }),
    ).resolves.toBe(true);
    expect(consumeCertainSendRefusal('cid-tab-409-dup')).toBe(false);
  });

  // ui/design: inbox/todo-count/phone-*
  it('shows the urgent to-dos quietly on the Inbox tab, only while nothing is unread', () => {
    const store = new TodoStore();
    const open = (n: number) => Array.from({ length: n }, (_, i) => ({ id: `t${i}`, kind: 'message', answered_at: null, hurry: 'urgent' }) as unknown as TodoItem);
    store.seed({ todos: open(6), todosStatus: 'loaded', todosLoadedOnce: true });
    const bar = (state: Partial<InboxState>, capabilities = capabilitiesFor('owner')) => (
      <TodosContext.Provider value={{ ...INERT_TODOS_CONTEXT, store }}>
        <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: null, instanceRole: null, capabilities }}>
          <BotsContext.Provider value={bots({})}>
            <WorkbenchInboxContext.Provider value={{ unreadBySession: {}, unreadLoaded: true, badgeTotal: 0, totalUnread: 0, ...state } as unknown as InboxState}>
              <MemoryRouter><WorkbenchMobileTabBar items={[{ to: '/inbox', label: 'nav.inbox', icon: Inbox }]} barHidden={false} /></MemoryRouter>
            </WorkbenchInboxContext.Provider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </TodosContext.Provider>
    );
    const quiet = () => document.querySelector('[data-nav-todo-count]')?.textContent ?? null;
    const tab = () => screen.getByRole('link', { name: /inbox/ });
    const view = render(bar({}));
    expect(quiet()).toBe('6');
    expect(screen.getByRole('link', { name: 'workbench.inbox.navTodos:{"count":6}' })).toBe(tab());
    act(() => store.seed({ todos: open(3).map((each, i) => ({ ...each, hurry: i ? null : 'urgent' })) }));
    expect(quiet()).toBe('1');
    act(() => store.seed({ todos: open(120) }));
    expect(quiet()).toBe('99+');

    view.rerender(bar({ badgeTotal: 3, totalUnread: 3 }));
    expect([quiet(), tab().textContent, tab().getAttribute('aria-label')]).toEqual([null, '3nav.inbox', null]);
    // Unread only in a kind whose notifications are off: nothing here, as before.
    view.rerender(bar({ totalUnread: 3 }));
    expect([quiet(), tab().textContent]).toEqual([null, 'nav.inbox']);
    view.rerender(bar({ unreadLoaded: false }));
    expect(quiet()).toBeNull();
    view.rerender(bar({}, capabilitiesFor('viewer')));
    expect(quiet()).toBeNull();
  });
});
