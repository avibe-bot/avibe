/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext } from '../../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import en from '../../../i18n/en.json';
import { type Bot } from '@/lib/bots';
import { FINGER_HELD_ATTRIBUTE } from '@/lib/fingerHold';
import { loadVoiceRuntime } from '@/lib/voiceRuntimeLoader';
import { VoiceTranscriptionError } from '@/lib/voiceTranscription';
import { BotHoldProvider } from './BotHold';
import { useBotHold } from './BotHoldContext';

// Exercises the Bot strip hold end-to-end with the REAL `useHoldToTalk`, `BotHoldProvider`,
// `VoiceCard`, and `VoiceArcOverlay` (no mocked phase): Ruling 1 requires page-started holds
// inside the iOS App (`voiceHold` 4+) to show the card at start, show "Starting the microphone…"
// after 300 ms, and vibrate + switch to listening on the first non-zero audio.

type FakeTake = {
  input: { onAudio?: () => void; onLevel?: (rms: number) => void; nativeCapture?: unknown };
  done: Promise<string>;
  resolve: (text: string) => void;
  reject: (error: unknown) => void;
  start: ReturnType<typeof vi.fn>;
  finish: ReturnType<typeof vi.fn>;
  abort: ReturnType<typeof vi.fn>;
  canRetry: ReturnType<typeof vi.fn>;
  retry: ReturnType<typeof vi.fn>;
  voiced: ReturnType<typeof vi.fn>;
  id: string;
  captureClass: ReturnType<typeof vi.fn>;
  landed: ReturnType<typeof vi.fn>;
  detach: ReturnType<typeof vi.fn>;
  setAside: ReturnType<typeof vi.fn>;
};

const state = vi.hoisted(() => ({
  takes: [] as FakeTake[],
  startingCard: true,
  impact: vi.fn(async () => true),
  notify: vi.fn(async () => true),
  sendSessionMessage: vi.fn(async () => ({ id: 'msg_1' })),
}));

vi.mock('@/lib/showPageVoiceDictation', () => ({
  ShowPageVoiceDictation: class {
    constructor(input: FakeTake['input']) {
      let resolve!: (text: string) => void;
      let reject!: (error: unknown) => void;
      const done = new Promise<string>((ok, no) => { resolve = ok; reject = no; });
      void done.catch(() => undefined);
      const take: FakeTake = {
        input,
        done,
        resolve,
        reject,
        start: vi.fn(async () => undefined),
        finish: vi.fn(),
        abort: vi.fn(() => reject(new VoiceTranscriptionError('cancelled'))),
        canRetry: vi.fn(() => false),
        retry: vi.fn(async () => ''),
        voiced: vi.fn(() => false),
        id: `strip-take-${state.takes.length + 1}`,
        captureClass: vi.fn(() => 'no_frames'),
        landed: vi.fn(),
        detach: vi.fn(),
        setAside: vi.fn(async () => false),
      };
      state.takes.push(take);
      return take;
    }
  },
}));

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: vi.fn(async () => ({
    ok: true,
    json: async () => ({ available: true, consent: 'granted', app_hold: true }),
  })),
}));

vi.mock('@/lib/avibeFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/avibeFetch')>()),
  primeCloudToken: vi.fn(),
}));

vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('../../../context/ApiContext', () => ({
  useApi: () => ({
    sendSessionMessage: state.sendSessionMessage,
    listSessionMessages: vi.fn(async () => ({ messages: [], next_after_id: null })),
  }),
}));

vi.mock('@/lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/native')>()),
  get VOICE_HOLD_STARTING_CARD() { return state.startingCard; },
  hasNativeVoiceCapture: () => true,
  hasNativeVoiceHold: () => true,
  hasNativeVoiceHoldLive: () => state.startingCard,
  nativeVoicePermission: async () => 'granted',
  nativeVoiceCapturePrepare: async () => true,
  nativeVoiceCaptureKeepAwake: async () => true,
  nativeHapticImpact: state.impact,
  nativeHapticNotify: state.notify,
}));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const pm: Bot = {
  handle: 'pm',
  display_name: 'PM',
  avatar: { kind: 'initial', bg: '#111' },
  role: 'PM',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: false,
};

function StripAvatar() {
  const { bind } = useBotHold();
  const h = bind!(pm);
  return (
    <div data-bot-strip-row>
      <button
        type="button"
        data-bot-hold-anchor="pm"
        onPointerDown={(event) => h.onPointerDown(event, () => {})}
        onPointerMove={h.onPointerMove}
        onPointerUp={h.onPointerUp}
        onPointerCancel={h.onPointerCancel}
      >
        PM
      </button>
    </div>
  );
}

beforeAll(async () => {
  await loadVoiceRuntime();
  await import('./BotHoldActiveLayer');
});

beforeEach(() => {
  vi.useFakeTimers();
  state.takes = [];
  state.startingCard = true;
  state.impact.mockClear();
  state.notify.mockClear();
  state.sendSessionMessage.mockClear();
});

afterEach(async () => {
  cleanup();
  await vi.advanceTimersByTimeAsync(20);
  vi.useRealTimers();
});

describe('Bot strip hold on iOS voiceHold 4+ (real useHoldToTalk, no mocked phase)', () => {
  it('shows Starting the microphone after 300 ms without audio, then vibrates and switches to Listening on first non-zero audio', async () => {
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <InstanceAuthorizationContext.Provider value={{
            loaded: true,
            capabilities: { can_chat: true, can_admin: true, can_manage_bots: true, can_view: true },
          } as never}>
            <BotsContext.Provider value={{
              enabled: true,
              bots: [pm],
              botForHandle: (handle) => (handle === 'pm' ? pm : undefined),
              displayName: (bot) => bot.display_name,
              holdOrder: () => () => {},
            } as never}>
              <BotHoldProvider>
                <StripAvatar />
              </BotHoldProvider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    await act(async () => undefined);

    const button = screen.getByRole('button', { name: 'PM' });
    fireEvent.pointerDown(button, { button: 0, pointerId: 1, pointerType: 'touch', clientX: 60, clientY: 120 });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    await act(async () => {
      vi.advanceTimersByTime(200);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(state.takes).toHaveLength(1);
    expect(state.takes[0].input.nativeCapture).toBe(true);
    // Card appears immediately in listening, with NO vibration yet.
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(state.impact).not.toHaveBeenCalledWith('medium');

    // After 300 ms without real audio: shows Starting the microphone… and hintCancel (Ruling 5).
    await act(async () => {
      vi.advanceTimersByTime(300);
    });
    expect(screen.getByText('Starting the microphone…')).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="starting"]')).toBeTruthy();
    expect(screen.getByText(en.voice.hintCancel)).toBeTruthy();
    expect(state.impact).not.toHaveBeenCalledWith('medium');

    // First non-zero audio arrives: vibrates ONCE and switches to Listening…
    await act(async () => {
      state.takes[0].input.onAudio?.();
    });
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="live"]')).toBeTruthy();
    expect(state.impact).toHaveBeenCalledTimes(1);
    expect(state.impact).toHaveBeenCalledWith('medium');

    // Release and resolve -> sends to PM.
    await act(async () => {
      vi.advanceTimersByTime(600);
    });
    fireEvent.pointerUp(button, { pointerId: 1, clientX: 60, clientY: 120 });
    await act(async () => {
      state.takes[0].resolve('Hey PM');
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(state.sendSessionMessage).toHaveBeenCalledWith('ses_pm', {
      text: 'Hey PM',
      metadata: {
        input: 'voice',
        client_message_id: expect.any(String),
      },
    });
  });

  it('switches a page-started Bot strip hold to drawing 4e at 5 s without ending, then recovers at 7 s with one vibration and no clock jump', async () => {
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <InstanceAuthorizationContext.Provider value={{
            loaded: true,
            capabilities: { can_chat: true, can_admin: true, can_manage_bots: true, can_view: true },
          } as never}>
            <BotsContext.Provider value={{
              enabled: true,
              bots: [pm],
              botForHandle: (handle) => (handle === 'pm' ? pm : undefined),
              displayName: (bot) => bot.display_name,
              holdOrder: () => () => {},
            } as never}>
              <BotHoldProvider>
                <StripAvatar />
              </BotHoldProvider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    await act(async () => undefined);

    const button = screen.getByRole('button', { name: 'PM' });
    fireEvent.pointerDown(button, { button: 0, pointerId: 1, pointerType: 'touch', clientX: 60, clientY: 120 });
    await act(async () => {
      vi.advanceTimersByTime(200);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(state.takes).toHaveLength(1);
    expect(state.impact).not.toHaveBeenCalledWith('medium');

    // At 4.9 s still showing Starting the microphone….
    await act(async () => {
      vi.advanceTimersByTime(4_900);
    });
    expect(screen.getByText('Starting the microphone…')).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="starting"]')).toBeTruthy();

    // At 5.0 s switches to drawing 4e: Listening…, No sound from the microphone, flat meter, 0:05.
    await act(async () => {
      vi.advanceTimersByTime(100);
    });
    expect(screen.queryByText('Starting the microphone…')).toBeNull();
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
    expect(screen.getByText('0:05')).toBeTruthy();
    expect(screen.getByText(en.voice.hintHome)).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="live"]')).toBeTruthy();
    expect(state.takes[0].abort).not.toHaveBeenCalled();
    expect(state.impact).not.toHaveBeenCalledWith('medium');

    // First non-zero audio at 7.0 s: one vibration, ordinary listening card, clock stays 0:07.
    await act(async () => {
      vi.advanceTimersByTime(2_000);
    });
    expect(screen.getByText('0:07')).toBeTruthy();
    await act(async () => {
      state.takes[0].input.onAudio?.();
    });
    expect(screen.queryByText(en.voice.noSoundNow)).toBeNull();
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(screen.getByText('0:07')).toBeTruthy();
    expect(state.impact).toHaveBeenCalledTimes(1);
    expect(state.impact).toHaveBeenCalledWith('medium');
  });

  it('hides the locked send hint on a page-started Bot strip hold past 5 s and at 4:30 until sound arrives, then ends at 5:00 (Rule 14)', async () => {
    const prevWidth = window.innerWidth;
    const prevHeight = window.innerHeight;
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 844 });
    try {
      const mountStrip = () => {
        render(
          <I18nextProvider i18n={i18n}>
            <MemoryRouter>
              <InstanceAuthorizationContext.Provider value={{
                loaded: true,
                capabilities: { can_chat: true, can_admin: true, can_manage_bots: true, can_view: true },
              } as never}>
                <BotsContext.Provider value={{
                  enabled: true,
                  bots: [pm],
                  botForHandle: (handle) => (handle === 'pm' ? pm : undefined),
                  displayName: (bot) => bot.display_name,
                  holdOrder: () => () => {},
                } as never}>
                  <BotHoldProvider>
                    <StripAvatar />
                  </BotHoldProvider>
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </MemoryRouter>
          </I18nextProvider>,
        );
      };
      const lockStripHold = async () => {
        const button = screen.getByRole('button', { name: 'PM' });
        const rect = { left: 40, top: 740, right: 96, bottom: 796, width: 56, height: 56, x: 40, y: 740, toJSON: () => ({}) } as DOMRect;
        button.getBoundingClientRect = () => rect;
        button.getClientRects = () => [rect] as unknown as DOMRectList;
        fireEvent.pointerDown(button, { button: 0, pointerId: 1, pointerType: 'touch', clientX: 68, clientY: 768 });
        await act(async () => {
          vi.advanceTimersByTime(200);
          await Promise.resolve();
          await Promise.resolve();
        });
        const lockEl = document.querySelector<HTMLElement>('[data-voice-target="lock"]');
        expect(lockEl).toBeTruthy();
        const lockX = parseFloat(lockEl!.style.left);
        const lockY = 844 - parseFloat(lockEl!.style.bottom);
        fireEvent.pointerMove(button, { pointerId: 1, pointerType: 'touch', clientX: lockX, clientY: lockY });
        fireEvent.pointerUp(button, { pointerId: 1, pointerType: 'touch', clientX: lockX, clientY: lockY });
        expect(document.querySelector('[data-voice-target="send"]')).toBeTruthy();
      };

      // 1) Locked without sound: no send hint at 5 s beside "No sound from the microphone"; appears when sound arrives at 7 s, and 4:30 warning shows as always.
      mountStrip();
      await act(async () => undefined);
      await lockStripHold();
      expect(document.querySelector('[data-voice-hint]')).toBeNull();

      await act(async () => {
        vi.advanceTimersByTime(5_000);
      });
      expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
      expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
      expect(screen.getByText('0:05')).toBeTruthy();
      expect(document.querySelector('[data-voice-hint]')).toBeNull();
      expect(screen.queryByText(en.voice.hintLocked)).toBeNull();

      await act(async () => {
        vi.advanceTimersByTime(2_000);
      });
      expect(screen.getByText('0:07')).toBeTruthy();
      await act(async () => {
        state.takes[0].input.onAudio?.();
      });
      expect(screen.queryByText(en.voice.noSoundNow)).toBeNull();
      expect(screen.getByText(en.voice.hintLocked)).toBeTruthy();
      expect(state.impact).toHaveBeenCalledTimes(1);
      expect(state.impact).toHaveBeenCalledWith('medium');

      await act(async () => {
        vi.advanceTimersByTime(263_000);
      });
      expect(screen.getByText('4:30')).toBeTruthy();
      expect(screen.getByText(en.voice.hintLockedNearCap)).toBeTruthy();

      // 2) Locked, never any sound: no hint line at 5 s or at 4:30; ends at 5:00 with mic closed and noSound note.
      cleanup();
      await vi.advanceTimersByTimeAsync(20);
      state.takes = [];
      mountStrip();
      await act(async () => undefined);
      await lockStripHold();

      await act(async () => {
        vi.advanceTimersByTime(5_000);
      });
      expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
      expect(document.querySelector('[data-voice-hint]')).toBeNull();

      await act(async () => {
        vi.advanceTimersByTime(265_000);
      });
      expect(screen.getByText('4:30')).toBeTruthy();
      expect(screen.getByText(en.voice.noSoundNow)).toBeTruthy();
      expect(document.querySelector('[data-voice-hint]')).toBeNull();

      await act(async () => {
        vi.advanceTimersByTime(30_000);
      });
      expect(state.takes[0].abort).toHaveBeenCalled();
      expect(screen.queryByText(en.voice.noSoundNow)).toBeNull();
      expect(screen.getByText(en.voice.noSound)).toBeTruthy();
    } finally {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: prevWidth });
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: prevHeight });
    }
  });

  it('matches rc16 when VOICE_HOLD_STARTING_CARD is off: vibrates at start(), never shows Starting the microphone, no 10s end', async () => {
    state.startingCard = false;
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <InstanceAuthorizationContext.Provider value={{
            loaded: true,
            capabilities: { can_chat: true, can_admin: true, can_manage_bots: true, can_view: true },
          } as never}>
            <BotsContext.Provider value={{
              enabled: true,
              bots: [pm],
              botForHandle: (handle) => (handle === 'pm' ? pm : undefined),
              displayName: (bot) => bot.display_name,
              holdOrder: () => () => {},
            } as never}>
              <BotHoldProvider>
                <StripAvatar />
              </BotHoldProvider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    await act(async () => undefined);

    const button = screen.getByRole('button', { name: 'PM' });
    fireEvent.pointerDown(button, { button: 0, pointerId: 1, pointerType: 'touch', clientX: 60, clientY: 120 });
    await act(async () => {
      vi.advanceTimersByTime(200);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(state.takes).toHaveLength(1);
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(state.impact).toHaveBeenCalledTimes(1);
    expect(state.impact).toHaveBeenCalledWith('medium');

    // Past 300 ms and past 10 s: never shows "Starting the microphone…", never times out.
    await act(async () => {
      vi.advanceTimersByTime(11_000);
    });
    expect(screen.queryByText('Starting the microphone…')).toBeNull();
    expect(screen.getByText(en.pet.voice.listening)).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="live"]')).toBeTruthy();
    expect(screen.getByText(en.voice.hintHome)).toBeTruthy();
    expect(state.takes[0].abort).not.toHaveBeenCalled();
  });
});
