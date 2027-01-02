/* @vitest-environment jsdom */

import { useEffect } from 'react';
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import { BotsContext, type BotsState } from '../../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import type { Bot } from '../../../lib/bots';
import type { InstanceCapabilities } from '../../../lib/sessionInfo';
import { capabilitiesFor } from '../../../lib/testing/instanceRoleCapabilities';
import { BotHoldProvider } from './BotHold';
import { holdOwnsTouch, useBotHold } from './BotHoldContext';
import { ApiError } from '../../../lib/apiClient/transport';
import { consumeCertainSendRefusal } from '../../../lib/voiceSendIdentity';
import { MOUSE_HOLD_GESTURE } from '../../voice/useHoldToTalk';
import { noteVoiceStatus } from '../../../lib/voiceConsent';

// The hold's own path is useHoldToTalk's test, and the gesture on the strip is the browser's
// (e2e/voice-shortcut/strip.spec.ts). Here: the one hold every avatar shares stays usable when the
// Bot a take was for goes away.
const toast = vi.hoisted(() => ({ showToast: vi.fn() }));
const hold = vi.hoisted(() => ({
  phase: 'idle' as string,
  progress: 0,
  ringDurationMs: null as number | null,
  available: true as boolean | null,
  acceptsPress: undefined as boolean | undefined,
  discard: vi.fn(),
  sendLocked: vi.fn(),
  options: null as null | {
    onUnsentAway?: (kept: boolean) => void;
    send?: (text: string, metadata: Record<string, unknown>) => Promise<boolean>;
    prepareSend?: () => (text: string, metadata: Record<string, unknown>) => Promise<boolean>;
    onPressAccepted?: () => void;
    onPressReattached?: () => void;
    sendMetadata?: () => Record<string, unknown> | null | undefined;
    context?: () => unknown;
    onRingStart?: () => void;
    gesture?: ((pointerType: string) => unknown) | unknown;
    holdSurface?: string;
  },
  sendSessionMessage: vi.fn(),
  listSessionMessages: vi.fn(),
  prewarmVoiceCapture: vi.fn(async () => undefined),
  hasNativeVoiceCapture: vi.fn(() => false),
  idleCallbacks: [] as Array<() => void>,
}));
vi.mock('../../voice/useHoldToTalk', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../voice/useHoldToTalk')>()),
  useHoldToTalk: (options: NonNullable<typeof hold.options>) => ({
    ...((hold.options = options), {}),
    phase: hold.phase, acceptsPress: hold.acceptsPress, interruptReason: 'send-failed', text: hold.phase === 'starting' ? '' : 'heard', stash: '', seconds: hold.phase === 'starting' ? 0 : 3,
    progress: hold.progress, ringDurationMs: hold.ringDurationMs, outcome: null,
    available: hold.available, holdable: hold.phase !== 'interrupted', canRetry: false, micStarting: hold.phase === 'starting',
    bind: {
      onPointerDown: (event: { button: number; ctrlKey?: boolean }) => {
        if ((hold.acceptsPress ?? hold.phase === 'idle') && event.button === 0 && !event.ctrlKey) {
          options.onPressAccepted?.();
        }
      }, onPointerMove: () => {}, onPointerUp: () => {}, onPointerCancel: () => {},
      onLostPointerCapture: () => {}, onClick: () => {}, onContextMenu: () => {},
    },
    sendInterrupted: () => {}, sendLocked: hold.sendLocked, retry: () => {}, discard: hold.discard, dismiss: () => {},
  }),
}));
vi.mock('../../../lib/chatPrefetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../lib/chatPrefetch')>()),
  whenIdle: (run: () => void) => {
    hold.idleCallbacks.push(run);
    return () => {
      const idx = hold.idleCallbacks.indexOf(run);
      if (idx !== -1) hold.idleCallbacks.splice(idx, 1);
    };
  },
}));
vi.mock('../../../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../lib/native')>()),
  hasNativeVoiceCapture: () => hold.hasNativeVoiceCapture(),
}));
vi.mock('../../../lib/voiceRuntimeLoader', () => ({
  getLoadedVoiceRuntime: () => ({ prewarmVoiceCapture: hold.prewarmVoiceCapture }),
  loadVoiceRuntime: async () => ({ prewarmVoiceCapture: hold.prewarmVoiceCapture }),
}));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../../../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../context/ApiContext')>()),
  useApi: () => ({ sendSessionMessage: hold.sendSessionMessage, listSessionMessages: hold.listSessionMessages }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const bot = (handle: string): Bot => ({
  handle, display_name: handle, avatar: null, role: '', agent_name: handle, session_id: `ses_${handle}`, builtin: false, hide_details: true,
});
const pm = bot('pm');
const cso = bot('cso');

const state = (bots: Bot[], canManage = true): BotsState => ({
  enabled: true,
  canManage,
  bots,
  loaded: true,
  listed: true,
  mainBot: null,
  limit: { count: bots.length, max: 5 },
  atLimit: false,
  statusBySession: {},
  botForSession: (id) => bots.find((each) => each.session_id === id),
  botForAgent: (name) => bots.find((each) => each.agent_name === name),
  botForHandle: (handle) => bots.find((each) => each.handle === handle),
  displayName: (each) => each.display_name,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => true,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
});

/** An avatar bound to the shared hold, as the strip binds each of its own. */
function Avatar({ of }: { of: Bot }) {
  const { bind } = useBotHold();
  const handlers = bind?.(of);
  return <button type="button" onPointerDown={(event) => handlers?.onPointerDown(event, () => {})}>{of.handle}</button>;
}

const view = (bots: Bot[], capabilities: InstanceCapabilities = capabilitiesFor('owner')) => (
  <MemoryRouter>
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind: null, instanceRole: null, capabilities }}
    >
      <BotsContext.Provider value={state(bots, capabilities.is_instance_owner)}>
        <BotHoldProvider>
          <Avatar of={pm} />
        </BotHoldProvider>
      </BotsContext.Provider>
    </InstanceAuthorizationContext.Provider>
  </MemoryRouter>
);

describe('which touch moves the hold owns', () => {
  const held = (phase: string, progress: number) =>
    ({ handle: 'pm', phase, progress, pointer: 'touch' }) as unknown as Parameters<typeof holdOwnsTouch>[0];

  it('is the page\'s before the hold is reached, and the hold\'s from then, while the microphone opens', () => {
    expect(holdOwnsTouch(null)).toBe(false);
    expect(holdOwnsTouch(held('pressing', 0.5))).toBe(false);
    // Reached, the microphone still opening (11-20: the cue waits for capture).
    expect(holdOwnsTouch(held('pressing', 1))).toBe(true);
    expect(holdOwnsTouch(held('starting', 1))).toBe(true);
    expect(holdOwnsTouch(held('listening', 1))).toBe(true);
    expect(holdOwnsTouch(held('armed', 1))).toBe(true);
    expect(holdOwnsTouch(held('settling', 1))).toBe(false);
  });
});

describe('the hold every Bot avatar shares', () => {
  afterEach(() => {
    cleanup();
    hold.phase = 'idle';
    hold.progress = 0;
    hold.ringDurationMs = null;
    hold.available = true;
    hold.options = null;
    hold.discard.mockReset();
    hold.sendLocked.mockReset();
    hold.listSessionMessages.mockReset();
    hold.prewarmVoiceCapture.mockReset().mockResolvedValue(undefined);
    hold.hasNativeVoiceCapture.mockReset().mockReturnValue(false);
    hold.idleCallbacks.length = 0;
  });

  it("hears a take in the held Bot's own conversation", async () => {
    hold.listSessionMessages.mockResolvedValue({
      messages: [
        { author: 'user', type: 'user', text: '下周的发布排期呢', content: {} },
        { author: 'agent', type: 'result', text: '周四发 v2.3', content: {} },
      ],
      next_after_id: null,
    });
    const { getByText } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });

    await expect(hold.options?.context?.()).resolves.toEqual({ reply: '周四发 v2.3', userPrevious: '下周的发布排期呢' });
    expect(hold.listSessionMessages).toHaveBeenCalledWith('ses_pm', expect.objectContaining({ tail: true, cache: false }));
  });

  it("discards a take whose Bot is removed while it waits, so the other avatars can hold again", () => {
    const { getByText, rerender } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    // The send failed: the take waits on its card for the reader.
    hold.phase = 'interrupted';
    rerender(view([pm, cso]));
    expect(hold.discard).not.toHaveBeenCalled();

    // The PM is removed from Bots (its menu is still there): the take has nowhere to go.
    rerender(view([cso]));
    expect(hold.discard).toHaveBeenCalledTimes(1);
  });

  it('uses MOUSE_HOLD_GESTURE for mouse and tags its clicks and holds under bot_avatar', () => {
    render(view([pm, cso]));
    expect(hold.options?.holdSurface).toBe('bot_avatar');
    const gesture = hold.options?.gesture as (pointerType: string) => unknown;
    expect(gesture('mouse')).toEqual(MOUSE_HOLD_GESTURE);
    expect(gesture('touch')).toEqual({});
  });

  it('renders both the arc Send button and a clickable Send avatar above the z-40 shield while a strip take is locked', async () => {
    const { container, getByText, getAllByRole, rerender } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    hold.phase = 'locked';
    rerender(view([pm, cso]));
    let arcSend: HTMLButtonElement | null = null;
    await waitFor(() => {
      arcSend = container.querySelector<HTMLButtonElement>('[data-voice-target="send"]');
      expect(arcSend).toBeTruthy();
    });
    expect(arcSend!.getAttribute('aria-label')).toBe('voice.send');
    fireEvent.click(arcSend!);
    expect(hold.sendLocked).toHaveBeenCalledTimes(1);

    const sendButtons = getAllByRole('button', { name: 'voice.send' });
    const avatarSend = sendButtons.find((btn) => btn !== arcSend)!;
    expect(avatarSend.className).toContain('z-50');
    fireEvent.click(avatarSend);
    expect(hold.sendLocked).toHaveBeenCalledTimes(2);
  });

  it('disables hold-to-talk (and skips useHoldToTalk) for reads-only readers while enabling it for chatters and owner', () => {
    const viewViewer = render(view([pm, cso], capabilitiesFor('viewer')));
    expect(hold.options).toBeNull();
    viewViewer.unmount();

    const viewMember = render(view([pm, cso], capabilitiesFor('member')));
    expect(hold.options?.holdSurface).toBe('bot_avatar');
    viewMember.unmount();
  });

  it('keeps children mounted without remounting when an asynchronous non-owner roster enables Bot holds', () => {
    let mounts = 0;
    const ShellChild = () => {
      useEffect(() => { mounts += 1; }, []);
      return <Avatar of={pm} />;
    };
    const memberCaps = capabilitiesFor('member');
    const tree = (enabled: boolean) => (
      <MemoryRouter>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: memberCaps }}
        >
          <BotsContext.Provider value={{ ...state(enabled ? [pm, cso] : [], false), enabled }}>
            <BotHoldProvider>
              <ShellChild />
            </BotHoldProvider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>
    );

    const rendered = render(tree(false));
    expect(mounts).toBe(1);
    expect(hold.options).toBeNull();

    rendered.rerender(tree(true));
    expect(mounts).toBe(1);
    expect(hold.options?.holdSurface).toBe('bot_avatar');
  });

  it('starts loadVoiceContext once on onRingStart (never on fast taps) and reuses that promise in context()', async () => {
    noteVoiceStatus({ available: true, consent: 'granted' });
    hold.listSessionMessages.mockResolvedValue({
      messages: [
        { author: 'user', type: 'user', text: '早安', content: {} },
        { author: 'agent', type: 'result', text: '早安，今天做什么？', content: {} },
      ],
      next_after_id: null,
    });
    const { getByText } = render(view([pm, cso]));

    // Fast tap (< ringDelayMs): pointerDown without onRingStart triggers 0 listSessionMessages calls.
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    expect(hold.listSessionMessages).not.toHaveBeenCalled();

    // Crossing ringDelayMs triggers onRingStart -> starts listSessionMessages once.
    hold.options?.onRingStart?.();
    expect(hold.listSessionMessages).toHaveBeenCalledTimes(1);
    expect(hold.listSessionMessages).toHaveBeenCalledWith('ses_pm', expect.objectContaining({ tail: true, cache: false }));

    // startTake reading context() reuses the in-flight promise instead of issuing a second request.
    const ctxPromise = hold.options?.context?.();
    expect(hold.listSessionMessages).toHaveBeenCalledTimes(1);
    await expect(ctxPromise).resolves.toEqual({ reply: '早安，今天做什么？', userPrevious: '早安' });
  });

  it('does not prefetch loadVoiceContext on onRingStart when voice consent is not granted or voice is unavailable', () => {
    noteVoiceStatus({ available: true, consent: 'declined' });
    const { getByText, rerender } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    hold.options?.onRingStart?.();
    expect(hold.listSessionMessages).not.toHaveBeenCalled();

    noteVoiceStatus({ available: true, consent: 'granted' });
    hold.available = false;
    rerender(view([pm, cso]));
    hold.options?.onRingStart?.();
    expect(hold.listSessionMessages).not.toHaveBeenCalled();
  });

  it('idle-prewarms AudioContext/AudioWorklet when voice is available on web/desktop, without touching getUserMedia', () => {
    const getUserMedia = vi.fn();
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });

    // Read-only viewer: never mounts ActiveBotHold and never prewarms.
    const viewer = render(view([pm, cso], capabilitiesFor('viewer')));
    expect(hold.idleCallbacks).toHaveLength(0);
    viewer.unmount();

    // Unavailable voice: never prewarms.
    hold.available = false;
    const unavailable = render(view([pm, cso]));
    expect(hold.idleCallbacks).toHaveLength(0);
    unavailable.unmount();

    // Available web/desktop voice: schedules idle prewarm without requesting microphone access.
    hold.available = true;
    const ready = render(view([pm, cso]));
    expect(hold.idleCallbacks).toHaveLength(1);
    hold.idleCallbacks[0]();
    expect(hold.prewarmVoiceCapture).toHaveBeenCalledTimes(1);
    expect(getUserMedia).not.toHaveBeenCalled();
    ready.unmount();
  });

  it('propagates ringDurationMs through BotHoldContext for CSS-driven PressRing', () => {
    const observed = { held: null as ReturnType<typeof useBotHold>['held'] };
    const Observer = () => {
      const { held } = useBotHold();
      useEffect(() => {
        observed.held = held;
      }, [held]);
      return <Avatar of={pm} />;
    };
    const tree = () => (
      <MemoryRouter>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: capabilitiesFor('owner') }}
        >
          <BotsContext.Provider value={state([pm, cso], true)}>
            <BotHoldProvider>
              <Observer />
            </BotHoldProvider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>
    );

    const { getByText, rerender } = render(tree());
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    hold.phase = 'pressing';
    hold.progress = 0.01;
    hold.ringDurationMs = 250;
    rerender(tree());
    expect(observed.held).toMatchObject({ handle: 'pm', phase: 'pressing', progress: 0.01, ringDurationMs: 250 });
  });

  it('paints the static trough glow on the locked floating Send avatar so ::after breathes opacity', async () => {
    const { getByText, rerender } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    hold.phase = 'locked';
    rerender(view([pm, cso]));

    await waitFor(() => {
      const sendAvatar = document.querySelector<HTMLButtonElement>('button[aria-label="voice.send"].voice-avatar-breathe');
      expect(sendAvatar).not.toBeNull();
      expect(sendAvatar!.className).toContain('shadow-glow-md-mint');
      expect(sendAvatar!.className).not.toContain('shadow-glow-xl-mint');
    });
  });

  it('never attaches held_revision on BotHold even when voice context loads revised messages (whole body as today)', async () => {
    hold.sendSessionMessage.mockReset().mockResolvedValue({ id: 'msg_bot_voice' });
    hold.listSessionMessages.mockResolvedValue({
      messages: [
        { id: 'm_rev', author: 'agent', type: 'result', text: 'Rewritten reply', revision: 2, content: {} },
      ],
      next_after_id: null,
    });
    const { getByText } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'mouse' });
    // BotHold shows no messages: it passes no sendMetadata and does not read held_revision from voice context.
    expect(hold.options?.sendMetadata).toBeUndefined();
    await hold.options?.context?.();
    await expect(hold.options!.send!('Ping pm', { input: 'voice' })).resolves.toBe(true);
    expect(hold.sendSessionMessage).toHaveBeenCalledExactlyOnceWith('ses_pm', {
      text: 'Ping pm',
      metadata: { input: 'voice' },
    });
  });

  it('says that a spoken message did not go when its card is no longer there', () => {
    render(view([pm, cso]));
    act(() => hold.options?.onUnsentAway?.(true));
    expect(toast.showToast).toHaveBeenCalledExactlyOnceWith('voice.interrupted.sendFailed', 'error');
  });

  it('shows the starting card and 3-target arc on a Bot avatar while the microphone is still starting', async () => {
    const { getByText, rerender } = render(view([pm, cso]));
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'touch' });
    hold.phase = 'starting';
    rerender(view([pm, cso]));

    await waitFor(() => {
      expect(document.body.textContent).toContain('voice.starting');
      expect(document.querySelector('[data-voice-meter="starting"]')).not.toBeNull();
      expect(document.querySelector('[data-voice-target="lock"]')).not.toBeNull();
      expect(document.querySelector('[data-voice-target="cancel"]')).not.toBeNull();
    });
  });

  it('locks in each Bot recipient synchronously via prepareSend when a follow-up hold switches Bots during a slow send', async () => {
    hold.sendSessionMessage.mockReset().mockResolvedValue({ id: 'msg_bot_voice' });
    const twoAvatars = () => (
      <MemoryRouter>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: capabilitiesFor('owner') }}
        >
          <BotsContext.Provider value={state([pm, cso], true)}>
            <BotHoldProvider>
              <Avatar of={pm} />
              <Avatar of={cso} />
            </BotHoldProvider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>
    );
    const { getByText, rerender } = render(twoAvatars());

    // Hold pm -> begins settling send -> prepareSend captures pm synchronously.
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'touch' });
    const sendPm = hold.options!.prepareSend!();

    // A refused Ctrl-click on cso while pm's send awaits the server must NOT redirect target to cso.
    hold.phase = 'settling';
    hold.acceptsPress = true;
    rerender(twoAvatars());
    fireEvent.pointerDown(getByText('cso'), { button: 0, ctrlKey: true, pointerType: 'mouse' });
    await expect(hold.options!.send!('Retry PM', { input: 'voice' })).resolves.toBe(true);
    expect(hold.sendSessionMessage).toHaveBeenLastCalledWith('ses_pm', {
      text: 'Retry PM',
      metadata: { input: 'voice' },
    });

    // A genuine follow-up hold on cso switches target to cso without redirecting pm's bound sender.
    fireEvent.pointerDown(getByText('cso'), { button: 0, pointerType: 'touch' });
    const sendCso = hold.options!.prepareSend!();

    await expect(sendPm('To PM', { input: 'voice' })).resolves.toBe(true);
    await expect(sendCso('To CSO', { input: 'voice' })).resolves.toBe(true);
    expect(hold.sendSessionMessage).toHaveBeenCalledWith('ses_pm', {
      text: 'To PM',
      metadata: { input: 'voice' },
    });
    expect(hold.sendSessionMessage).toHaveBeenCalledWith('ses_cso', {
      text: 'To CSO',
      metadata: { input: 'voice' },
    });

    // If a Bot is removed from the roster while its take is queued, prepareSend refuses to post.
    rerender(
      <MemoryRouter>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: capabilitiesFor('owner') }}
        >
          <BotsContext.Provider value={state([cso], true)}>
            <BotHoldProvider>
              <Avatar of={cso} />
            </BotHoldProvider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );
    await expect(sendPm('After removal', { input: 'voice' })).resolves.toBe(false);
    hold.acceptsPress = undefined;
  });

  it('marks certain send refusals on BotHold while preserving client_message_id after an uncertain 503', async () => {
    const pm = bot('pm', 'PM');
    const { getByText } = render(
      <MemoryRouter>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: capabilitiesFor('owner') }}
        >
          <BotsContext.Provider value={state([pm], true)}>
            <BotHoldProvider>
              <Avatar of={pm} />
            </BotHoldProvider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );
    fireEvent.pointerDown(getByText('pm'), { button: 0, pointerType: 'touch' });

    hold.sendSessionMessage.mockRejectedValueOnce(new ApiError('Unavailable', 503, null, { error: 'proxy_503' }));
    await expect(
      hold.options!.send!('Uncertain bot send', { input: 'voice', client_message_id: 'cid-bot-503' }),
    ).resolves.toBe(false);
    expect(consumeCertainSendRefusal('cid-bot-503')).toBe(false);

    hold.sendSessionMessage.mockRejectedValueOnce(
      new ApiError('Retired', 502, null, { state: 'retired', dispatch_error: 'dispatch_failed' }),
    );
    await expect(
      hold.options!.send!('Retired bot send', { input: 'voice', client_message_id: 'cid-bot-502' }),
    ).resolves.toBe(false);
    expect(consumeCertainSendRefusal('cid-bot-502')).toBe(true);

    hold.sendSessionMessage.mockRejectedValueOnce(
      new ApiError('Conflict', 409, null, { state: 'retired', duplicate: true, dispatch_error: 'dispatch_failed' }),
    );
    await expect(
      hold.options!.send!('Duplicate retired bot send', { input: 'voice', client_message_id: 'cid-bot-409-dup' }),
    ).resolves.toBe(true);
    expect(consumeCertainSendRefusal('cid-bot-409-dup')).toBe(false);
  });
});
