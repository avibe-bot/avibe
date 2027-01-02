/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useLayoutEffect, useRef } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { NATIVE_HOLD_GONE } from '../../lib/nativeVoiceCapture';
import { nativeCaptureEndedError } from '../../lib/nativeCaptureEnd';
import { noteAppVoice } from '../../lib/appVoice';
import { NATIVE_HOLD_GRACE_MS } from '../../lib/nativeVoiceHold';
import { VoiceCaptureTrace } from '../../lib/voiceCaptureTrace';
import { answerVoiceConsent, closeVoiceConsent, noteVoiceStatus, voiceConsentAsking } from '../../lib/voiceConsent';
import * as voiceRuntimeLoader from '../../lib/voiceRuntimeLoader';
const { loadVoiceRuntime } = voiceRuntimeLoader;
import { VoiceTranscriptionError } from '../../lib/voiceTranscription';
import { MobileBotCenter } from '../MobileChrome';
import { MOUSE_HOLD_GESTURE, useHoldLive, useHoldToTalk, type HoldToTalkOptions } from './useHoldToTalk';
import { PressRing } from './ComposerHold';

// The hold's whole path (ui/design: mobile/main-bot-voice/*) against a stand-in for the
// dictation pipeline: what a press becomes, what is sent, and what is kept when a take
// is cut off. The pipeline itself is ShowPageVoiceDictation's own test.

type Fake = {
  input: {
    onPreviewParts?: (preview: { text: string; stash: string }) => void;
    onCleanupProgress?: (progress: { text: string; rest: string; spokenEnd: number }) => void;
    onWeakConnection?: (weak: boolean) => void;
    context?: unknown;
    onLevel?: (rms: number) => void;
    onAudio?: () => void;
    onCaptureState?: (state: 'live' | 'recorder' | 'no_sound') => void;
    nativeCapture?: boolean | { adopt: string } | { desktopAdopt: string };
    pressedAt?: number;
    holdMiss?: string;
    holdStart?: { ms: number; source: 'mouse_status' | 'status' | 'default' };
    holdSurface?: 'composer' | 'bot_avatar' | 'main_bot_tab';
    stream?: Promise<MediaStream>;
  };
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
  streamCleanupMinChars: ReturnType<typeof vi.fn>;
  cleanupOutcome: ReturnType<typeof vi.fn>;
};

const pipeline = vi.hoisted(() => ({
  takes: [] as Fake[],
  asr: { available: true, consent: 'granted' as 'granted' | 'declined' | null, appHold: true },
  permission: 'granted' as PermissionState,
  captureActive: false,
  /** How long the microphone and audio graph take to open. */
  startMs: 0,
  startError: null as unknown,
  /** What the dictation decides when the reader stops waiting: keep the take, or discard it. */
  keepOnSetAside: true,
  /** Server-advertised threshold for in-place streaming cleanup (`null` = older server). */
  streamCleanupMinChars: null as number | null,
  /** Cleanup outcome reported by the take's final frame (`null` = unspecified / success). */
  cleanupOutcome: null as 'success' | 'fallback' | null,
}));
const native = vi.hoisted(() => ({
  impact: vi.fn(),
  notify: vi.fn(),
  selection: vi.fn(),
  permission: vi.fn(),
  canRequestPermission: vi.fn(() => false),
  requestPermission: vi.fn(async () => null as 'granted' | 'denied' | 'prompt' | null),
  android: vi.fn(() => false),
  compatibility: vi.fn(() => false),
  capture: vi.fn(() => false),
  prepare: vi.fn(async () => true),
  keepAwake: vi.fn(async (_enabled: boolean) => true),
  /** The App recognises holds itself (`voiceHold`), what it answers to a list of surfaces, the
   *  takes the page refused, and what listens to its word about a press. */
  hold: vi.fn(() => false),
  holdLive: vi.fn(() => false),
  startingCard: false,
  surfaces: vi.fn(async (_surfaces: { id: string }[], _holdMs: number) => 'ok'),
  reject: vi.fn(async (_take: string) => undefined),
  holdListeners: [] as ((event: { phase: string; take: string; surface?: string; step?: string }) => void)[],
}));

vi.mock('../../lib/showPageVoiceDictation', () => ({
  ShowPageVoiceDictation: class {
    constructor(input: Fake['input']) {
      let resolve!: (text: string) => void;
      let reject!: (error: unknown) => void;
      const done = new Promise<string>((ok, no) => {
        resolve = ok;
        reject = no;
      });
      void done.catch(() => undefined);
      const take: Fake = {
        input,
        done,
        resolve,
        reject,
        start: vi.fn(() => {
          const { startError, startMs } = pipeline;
          return new Promise<void>((ready, refuse) => setTimeout(() => {
            if (startError) refuse(startError);
            else ready();
          }, startMs));
        }),
        finish: vi.fn(),
        abort: vi.fn(() => reject(new VoiceTranscriptionError('cancelled'))),
        shelve: vi.fn(),
        unshelve: vi.fn(() => true),
        canRetry: vi.fn(() => true),
        retry: vi.fn(async () => 'heard again'),
        voiced: vi.fn(() => false),
        isSilent: vi.fn(() => true),
        id: `take-${pipeline.takes.length + 1}`,
        captureClass: vi.fn(() => 'sound'),
        landed: vi.fn(),
        detach: vi.fn(),
        // As the dictation does: its requests stop, `done` rejects as cancelled, and it says
        // whether the take was kept.
        setAside: vi.fn(async () => {
          reject(new VoiceTranscriptionError('cancelled'));
          return pipeline.keepOnSetAside;
        }),
        streamCleanupMinChars: vi.fn(() => pipeline.streamCleanupMinChars),
        cleanupOutcome: vi.fn(() => pipeline.cleanupOutcome),
      };
      pipeline.takes.push(take);
      return take;
    }
  },
}));
const telemetry = vi.hoisted(() => ({ emit: vi.fn() }));
vi.mock('../../lib/voiceTelemetry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/voiceTelemetry')>()),
  emitVoiceTelemetry: telemetry.emit,
}));
vi.mock('../../lib/apiFetch', () => ({
  apiFetch: vi.fn(async () => ({
    ok: true,
    json: async () => ({ available: pipeline.asr.available, consent: pipeline.asr.consent, app_hold: pipeline.asr.appHold }),
  })),
}));
vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/avibeFetch')>()),
  primeCloudToken: vi.fn(),
}));
vi.mock('../../lib/voiceRecording', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/voiceRecording')>()),
  prewarmVoiceCapture: vi.fn(async () => undefined),
  isVoiceCaptureActive: () => pipeline.captureActive,
}));
vi.mock('../../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/native')>()),
  nativeHapticImpact: native.impact,
  nativeHapticNotify: native.notify,
  nativeHapticSelection: native.selection,
  nativeVoicePermission: native.permission,
  hasNativeVoicePermissionRequest: native.canRequestPermission,
  nativeVoiceRequestPermission: native.requestPermission,
  isAndroidNativeShell: native.android,
  isAndroidCompatibility: native.compatibility,
  watchNativeCompatibilityReady: (probe: () => void) => {
    probe();
    if (!native.compatibility()) return;
    const event = 'avibe:android-compat-bridge-ready';
    window.addEventListener(event, probe);
    return () => window.removeEventListener(event, probe);
  },
  hasNativeVoiceCapture: native.capture,
  nativeVoiceCapturePrepare: native.prepare,
  nativeVoiceCaptureKeepAwake: native.keepAwake,
  hasNativeVoiceHold: native.hold,
  get VOICE_HOLD_STARTING_CARD() { return native.startingCard; },
  hasNativeVoiceHoldLive: () => native.startingCard && native.holdLive(),
  nativeVoiceHoldSurfaces: native.surfaces,
  nativeVoiceHoldReject: native.reject,
  onNativeVoiceHold: (handler: (typeof native.holdListeners)[number]) => {
    native.holdListeners.push(handler);
    return () => {
      native.holdListeners = native.holdListeners.filter((listener) => listener !== handler);
    };
  },
}));

class PointerEventShim extends MouseEvent {
  pointerId: number;
  pointerType: string;
  constructor(type: string, init: PointerEventInit = {}) {
    super(type, init);
    this.pointerId = init.pointerId ?? 1;
    this.pointerType = init.pointerType ?? 'touch';
  }
}
vi.stubGlobal('PointerEvent', PointerEventShim);

// The latest render's hook value, published from an effect as a test probe reads it.
const probe: { current: ReturnType<typeof useHoldToTalk> | null } = { current: null };
function Harness(props: HoldToTalkOptions) {
  const value = useHoldToTalk(props);
  useLayoutEffect(() => {
    probe.current = value;
  });
  const { attachSurface, bind } = value;
  return <button type="button" data-testid="held" ref={attachSurface} {...bind} />;
}
const hold = new Proxy({} as ReturnType<typeof useHoldToTalk>, {
  get: (_, key: keyof ReturnType<typeof useHoldToTalk>) => probe.current![key],
});

const send = vi.fn<HoldToTalkOptions['send']>();
const onTap = vi.fn();

async function mount(options: Partial<HoldToTalkOptions> = {}) {
  render(<Harness send={send} onTap={onTap} {...options} />);
  await act(async () => undefined); // the ASR status read
  return screen.getByTestId('held');
}
const flush = () => act(async () => {
  await Promise.resolve();
  await Promise.resolve();
});
const down = (el: HTMLElement, y = 500, pointerType = 'touch') => fireEvent.pointerDown(el, { button: 0, pointerId: 1, clientX: 100, clientY: y, pointerType });
const move = (el: HTMLElement, y: number, x = 100) => fireEvent.pointerMove(el, { pointerId: 1, clientX: x, clientY: y });
const up = (el: HTMLElement, y = 500, x = 100) => fireEvent.pointerUp(el, { pointerId: 1, clientX: x, clientY: y });
async function holdFor(el: HTMLElement, ms = 200) {
  down(el);
  await act(async () => {
    vi.advanceTimersByTime(ms);
  });
  await flush();
  // The microphone opens on a timer of its own (pipeline.startMs, 0 by default).
  await act(async () => {
    vi.advanceTimersByTime(0);
  });
  await flush();
}
const speak = (text: string, stash = '') => act(() => pipeline.takes.at(-1)!.input.onPreviewParts?.({ text, stash }));
const elapse = (ms: number) => act(async () => {
  vi.advanceTimersByTime(ms);
});

beforeAll(async () => {
  await loadVoiceRuntime();
});

beforeEach(() => {
  vi.useFakeTimers();
  pipeline.takes = [];
  pipeline.asr.available = true;
  pipeline.asr.consent = 'granted';
  pipeline.asr.appHold = true;
  closeVoiceConsent();
  pipeline.permission = 'granted';
  pipeline.captureActive = false;
  pipeline.startMs = 0;
  pipeline.startError = null;
  pipeline.keepOnSetAside = true;
  send.mockReset().mockResolvedValue(true);
  telemetry.emit.mockReset();
  onTap.mockReset();
  native.impact.mockReset().mockResolvedValue(true);
  native.notify.mockReset().mockResolvedValue(true);
  native.selection.mockReset().mockResolvedValue(true);
  native.permission.mockReset().mockResolvedValue(null);
  native.canRequestPermission.mockReset().mockReturnValue(false);
  native.requestPermission.mockReset().mockResolvedValue(null);
  native.capture.mockReset().mockReturnValue(false);
  native.android.mockReset().mockReturnValue(false);
  native.compatibility.mockReset().mockReturnValue(false);
  native.prepare.mockReset().mockResolvedValue(true);
  native.hold.mockReset().mockReturnValue(false);
  native.holdLive.mockReset().mockReturnValue(false);
  native.startingCard = false;
  native.surfaces.mockReset().mockResolvedValue('ok');
  native.reject.mockReset().mockResolvedValue(undefined);
  native.holdListeners = [];
  Object.defineProperty(navigator, 'permissions', {
    configurable: true,
    value: { query: vi.fn(async () => ({ state: pipeline.permission })) },
  });
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: vi.fn(async () => ({ getTracks: () => [] })) },
  });
});
afterEach(async () => {
  delete (window as { __AVIBE_DESKTOP_SHELL__?: true }).__AVIBE_DESKTOP_SHELL__;
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_MIC__');
  // A Desktop take keeps the Mac's answer for later pages: none of it reaches the next test.
  window.localStorage.removeItem('avibe.voice.desktopMicOpened');
  cleanup();
  // A frame, and the App's answer: an unmounted surface is taken back from the App (lib/nativeVoiceHold).
  await vi.advanceTimersByTimeAsync(20);
  vi.useRealTimers();
});

describe('useHoldToTalk', () => {
  it('in the iOS App, readies its microphone on entering and lets the App record an allowed hold', async () => {
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('granted');
    const prewarm = vi.mocked((await import('../../lib/voiceRecording')).prewarmVoiceCapture);
    prewarm.mockClear();
    const el = await mount();
    // Ready on entering, nothing started: no microphone indicator until a hold.
    expect(native.prepare).toHaveBeenCalledTimes(1);
    const pressedAt = Date.now();
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    // The press's start, for the trace: press to first audio is what the hold is judged by.
    expect(pipeline.takes[0].input.pressedAt).toBe(pressedAt);
    // The page's own audio context is not warmed for a take the App records.
    expect(prewarm).not.toHaveBeenCalled();
  });

  it('records through the page when the App cannot', async () => {
    native.capture.mockReturnValue(false);
    const el = await mount();
    expect(native.prepare).not.toHaveBeenCalled();
    await holdFor(el);
    expect(pipeline.takes[0].input.nativeCapture).toBeUndefined();
  });

  it('treats a short press as a tap, inside the release, and opens no microphone', async () => {
    const el = await mount();
    down(el);
    // A finger holds 200 ms (owner decision, 2026-11-04): released before it, the press is a tap.
    await elapse(150);
    up(el);
    expect(onTap).toHaveBeenCalledTimes(1);
    expect(pipeline.takes).toHaveLength(0);
    expect(hold.phase).toBe('idle');
  });

  it('reads the conversation when the microphone opens, not on a tap', async () => {
    const context = vi.fn(() => ({ reply: '上一条回复', userPrevious: '上一条消息' }));
    const el = await mount({ context });
    down(el);
    await elapse(150);
    up(el);
    expect(context).not.toHaveBeenCalled();

    await holdFor(el);
    expect(context).toHaveBeenCalledOnce();
    expect(pipeline.takes[0].input.context).toEqual({ reply: '上一条回复', userPrevious: '上一条消息' });
  });

  it("hands the card the microphone's level while the take records, and quiet once it ends", async () => {
    const el = await mount();
    await holdFor(el);
    act(() => pipeline.takes[0].input.onLevel?.(0.3));
    expect(hold.level.read()).toBe(0.3);

    await speak('好');
    await elapse(1_000);
    act(() => pipeline.takes[0].input.onLevel?.(0.2));
    up(el);
    await act(async () => pipeline.takes[0].resolve('好'));
    await flush();
    expect(hold.phase).toBe('idle');
    expect(hold.level.read()).toBe(0);
  });

  it('gives a press that moves before the hold back to the page: no tap, no take', async () => {
    const el = await mount();
    down(el);
    move(el, 488);
    await elapse(400);
    up(el, 488);
    expect(onTap).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(0);
  });

  // Before the hold a mouse press is not captured (its mouseup and click stay the element's), so
  // the window follows it: off the element, a move still gives it back and a release still ends it.
  it('follows a mouse press off the element until the hold, so the microphone never opens after the button is up', async () => {
    const el = await mount();
    down(el, 500, 'mouse');
    fireEvent.pointerMove(document.body, { pointerId: 1, clientX: 100, clientY: 460 });
    expect(hold.phase).toBe('idle');
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 460 });

    down(el, 500, 'mouse');
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 503 });
    expect(hold.phase).toBe('idle');
    await elapse(600);
    await flush();
    expect(onTap).toHaveBeenCalledTimes(1);
    expect(pipeline.takes).toHaveLength(0);
    expect(hold.phase).toBe('idle');
  });

  // The owner (11-20): a word spoken right at the cue was lost. On his iPhone the microphone opens
  // about 0.5 s (p90 1 s) after the hold is reached (602 takes' capture traces), so the cue that
  // says "speak now" (the haptic and the listening card) comes only once capture has started.
  it('gives the speak-now cue only once the microphone is capturing, not at the hold', async () => {
    pipeline.startMs = 500;
    const el = await mount();
    down(el);
    await act(async () => {
      vi.advanceTimersByTime(200);
    });
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(hold.phase).not.toBe('listening');
    expect(native.impact).not.toHaveBeenCalledWith('medium');

    await elapse(500);
    await flush();
    expect(hold.phase).toBe('listening');
    expect(native.impact).toHaveBeenCalledWith('medium');
  });

  it('gives no speak-now cue to a take armed to cancel when capture starts, and shows it once disarmed', async () => {
    pipeline.startMs = 500;
    const el = await mount();
    down(el);
    await act(async () => {
      vi.advanceTimersByTime(200);
    });
    await flush();
    move(el, 400);
    expect(hold.phase).toBe('armed');
    await elapse(500);
    await flush();
    expect(native.impact).not.toHaveBeenCalledWith('medium');
    move(el, 480);
    expect(hold.phase).toBe('listening');
  });

  it('keeps a release before the microphone is capturing a slip, not a sent take', async () => {
    pipeline.startMs = 500;
    const el = await mount();
    down(el);
    await act(async () => {
      vi.advanceTimersByTime(200);
    });
    await flush();
    move(el, 470);
    expect(hold.phase).not.toBe('listening');
    up(el);
    await elapse(500);
    await flush();
    expect(send).not.toHaveBeenCalled();
    expect(native.impact).not.toHaveBeenCalledWith('medium');
  });

  it('records from 200 ms, shows the live words, and sends the final text as a voice message on release', async () => {
    const el = await mount();
    await holdFor(el);
    expect(hold.phase).toBe('listening');
    await speak('帮我看一下', '周一');
    expect(hold.phase).toBe('recording');
    expect([hold.text, hold.stash]).toEqual(['帮我看一下', '周一']);

    await elapse(2_000);
    up(el);
    const take = pipeline.takes[0];
    expect(take.finish).toHaveBeenCalled();
    expect(hold.phase).toBe('settling');
    await act(async () => take.resolve('帮我看一下周一的发布'));
    await flush();

    expect(send).toHaveBeenCalledWith('帮我看一下周一的发布', { input: 'voice' });
    expect(hold.outcome).toBe('sent');
    expect(hold.phase).toBe('idle');
    expect(native.impact).toHaveBeenNthCalledWith(1, 'medium');
    expect(native.impact).toHaveBeenNthCalledWith(2, 'light');
  });

  it('arms cancel 80 px up, disarms under 60 px, and a release while armed sends nothing', async () => {
    const el = await mount();
    await holdFor(el);
    await speak('不要了');
    move(el, 500 - 81);
    expect(hold.phase).toBe('armed');
    move(el, 500 - 70);
    expect(hold.phase).toBe('armed');
    move(el, 500 - 59);
    expect(hold.phase).toBe('recording');
    move(el, 500 - 90);
    await elapse(2_000);
    up(el, 410);
    await flush();

    expect(pipeline.takes[0].shelve).toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('cancelled');
    // Into the cancel position and back out of it feel different: rigid in, soft out.
    expect(native.impact.mock.calls.map(([style]) => style)).toEqual(['medium', 'rigid', 'soft', 'rigid']);
    expect(native.selection).not.toHaveBeenCalled();
    expect(native.notify).toHaveBeenCalledWith('warning');
  });

  // WebKit can lose a finger's capture during a slide without a lost-capture, and the release then
  // goes to where the finger lifted (iOS hold smoke: pointer-up on the body). The window hears it.
  it("ends a finger's hold on a release the element never hears: sends it, or cancels it when armed", async () => {
    const el = await mount();
    await holdFor(el);
    await speak('发出去');
    await elapse(2_000);
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 500 });
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
    await act(async () => pipeline.takes[0].resolve('发出去'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);
    expect(hold.outcome).toBe('sent');

    await holdFor(el);
    await speak('不要了');
    move(el, 410);
    expect(hold.phase).toBe('armed');
    await elapse(2_000);
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 350 });
    await flush();
    expect(pipeline.takes[1].shelve).toHaveBeenCalled();
    expect(send).toHaveBeenCalledTimes(1);
    expect(hold.outcome).toBe('cancelled');
    expect(hold.phase).toBe('idle');
  });

  // Once the capture is lost, the moves go where the finger is too: a slide up to cancel is still
  // a cancel, and a press that moved off before the hold is still given back to the page.
  it("judges a finger's slide by the moves only the window hears", async () => {
    const el = await mount();
    await holdFor(el);
    await speak('不要了');
    fireEvent.pointerMove(document.body, { pointerId: 1, clientX: 100, clientY: 500 - 81 });
    expect(hold.phase).toBe('armed');
    await elapse(2_000);
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 400 });
    await flush();
    expect(pipeline.takes[0].shelve).toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('cancelled');
    // Into the cancel position once, for a move both paths heard: one rigid.
    move(el, 500 - 90);
    expect(native.impact.mock.calls.map(([style]) => style)).toEqual(['medium', 'rigid']);

    down(el);
    fireEvent.pointerMove(document.body, { pointerId: 1, clientX: 100, clientY: 470 });
    await elapse(400);
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 470 });
    expect(onTap).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(1);
  });

  it('ends a hold once when both the element and the window hear its release', async () => {
    const el = await mount();
    await holdFor(el);
    await speak('一次');
    await elapse(2_000);
    up(el);
    fireEvent.pointerUp(window, { pointerId: 1, clientX: 100, clientY: 500 });
    fireEvent.pointerCancel(window, { pointerId: 1 });
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
    await act(async () => pipeline.takes[0].resolve('一次'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);
    expect(hold.outcome).toBe('sent');

    // A tap, likewise: one tap, no take.
    down(el);
    await elapse(100);
    up(el);
    fireEvent.pointerUp(window, { pointerId: 1, clientX: 100, clientY: 500 });
    expect(onTap).toHaveBeenCalledTimes(1);
    expect(pipeline.takes).toHaveLength(1);
  });

  it("leaves a finger's hold alone when another pointer is released or cancelled", async () => {
    const el = await mount();
    await holdFor(el);
    await speak('还在说');
    fireEvent.pointerUp(document.body, { pointerId: 2, clientX: 100, clientY: 500 });
    fireEvent.pointerCancel(document.body, { pointerId: 2 });
    expect(hold.phase).toBe('recording');
    expect(pipeline.takes[0].finish).not.toHaveBeenCalled();
    expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
    await elapse(2_000);
    up(el);
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
  });

  it("stops the window hearing a finger's release once the press ends or the surface goes", async () => {
    const added = vi.spyOn(window, 'addEventListener');
    const removed = vi.spyOn(window, 'removeEventListener');
    const ends = (spy: typeof added) => spy.mock.calls
      .filter(([type, , options]) => ['pointermove', 'pointerup', 'pointercancel'].includes(type) && options === true)
      .map(([type, listener]) => [type, listener]);
    const el = await mount();
    down(el);
    await elapse(100);
    up(el);
    expect(ends(added)).toHaveLength(3);
    expect(ends(removed)).toEqual(ends(added));

    // Unmounted mid-hold.
    await holdFor(el);
    expect(ends(added)).toHaveLength(6);
    cleanup();
    expect(ends(removed)).toEqual(ends(added));
    added.mockRestore();
    removed.mockRestore();
  });

  // The wait at the hold was the device starting only then (owner, 11-25: the ring is full and
  // nothing happens yet). The press starts it, so at the hold the take only begins on it.
  describe('the microphone during a press', () => {
    // Most of these were written for a start at 150 ms, the number before one was set for every
    // surface: the instance says it here, as it may.
    beforeEach(() => noteAppVoice({ app_hold_start_ms: 150, mouse_hold_start_ms: null }));
    afterEach(() => noteAppVoice({ app_hold_start_ms: null, mouse_hold_start_ms: null }));
    const openStream = () => {
      const track = { stop: vi.fn() };
      vi.mocked(navigator.mediaDevices.getUserMedia).mockImplementation(async () => ({ getTracks: () => [track] }) as unknown as MediaStream);
      return track;
    };
    const opened = () => vi.mocked(navigator.mediaDevices.getUserMedia).mock.calls.length;
    const mouse = () => mount({ gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}) });
    /** What this page knows of the microphone, forgotten as a hold the microphone refused forgets
     *  it (earlier tests leave it known). Asks nothing of the device itself. */
    const forgetMicrophone = async (el: HTMLElement) => {
      pipeline.startError = new DOMException('Blocked', 'NotAllowedError');
      await holdFor(el);
      up(el);
      await flush();
      pipeline.startError = null;
    };

    it('opens it 150 ms into a press and hands it to the take at the hold, opening nothing then', async () => {
      const track = openStream();
      const el = await mount();
      down(el);
      await elapse(149);
      expect(opened()).toBe(0);
      await elapse(1);
      await flush();
      expect(opened()).toBe(1);
      expect(pipeline.takes).toHaveLength(0);
      await elapse(50);
      await flush();
      // The hold: the take starts on the open microphone, and nothing new is asked of the device.
      expect(pipeline.takes).toHaveLength(1);
      expect(opened()).toBe(1);
      const stream = await pipeline.takes[0].input.stream;
      expect(stream?.getTracks()).toEqual([track]);
      expect(track.stop).not.toHaveBeenCalled();
    });

    // Where the instance says nothing: 100 ms for a finger, 200 for a mouse, as the owner has it (2026-11-28 and
    // 11-30; everybody's default, Product 2026-12-30). What it says is for both, unless the mouse has its own.
    it('starts it when the instance says, at the pointer\'s own default where it says nothing', async () => {
      openStream();
      noteAppVoice({ app_hold_start_ms: null });
      const el = await mouse();
      down(el, 500, 'mouse');
      await elapse(199);
      await flush();
      expect(opened()).toBe(0);
      await elapse(1);
      await flush();
      expect(opened()).toBe(1);
      up(el);
      await flush();

      down(el);
      await elapse(99);
      await flush();
      expect(opened()).toBe(1);
      await elapse(1);
      await flush();
      expect(opened()).toBe(2);
      up(el);
      await flush();

      noteAppVoice({ app_hold_start_ms: 80 });
      down(el, 500, 'mouse');
      await elapse(79);
      await flush();
      expect(opened()).toBe(2);
      await elapse(1);
      await flush();
      expect(opened()).toBe(3);
      up(el);
      await flush();
    });

    it('closes it when the press ends before the hold: a tap records and sends nothing', async () => {
      const track = openStream();
      const el = await mount();
      down(el);
      await elapse(170);
      await flush();
      expect(opened()).toBe(1);
      up(el);
      await flush();
      expect(onTap).toHaveBeenCalledTimes(1);
      expect(track.stop).toHaveBeenCalledTimes(1);
      expect(pipeline.takes).toHaveLength(0);
      expect(send).not.toHaveBeenCalled();

      // A press that moved off is given back to the page, and closes it too.
      down(el);
      await elapse(170);
      await flush();
      move(el, 470);
      await flush();
      expect(track.stop).toHaveBeenCalledTimes(2);
      expect(pipeline.takes).toHaveLength(0);
    });

    it('opens nothing for an ordinary tap or click', async () => {
      openStream();
      const el = await mouse();
      down(el);
      await elapse(130);
      up(el);
      down(el, 500, 'mouse');
      await elapse(130);
      up(el);
      await flush();
      await elapse(400);
      expect(opened()).toBe(0);

      // A mouse held past it opens it, and its hold takes it.
      down(el, 500, 'mouse');
      await elapse(150);
      await flush();
      expect(opened()).toBe(1);
      await elapse(200);
      await flush();
      expect(pipeline.takes).toHaveLength(1);
      expect(pipeline.takes[0].input.stream).toBeDefined();
      expect(opened()).toBe(1);
    });

    it('opens nothing during a press unless the microphone is known to be allowed', async () => {
      openStream();
      const el = await mount();
      await forgetMicrophone(el);
      // The question this hold brings up is refused, so this page has no allowed answer after it.
      vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(new DOMException('Blocked', 'NotAllowedError'));
      pipeline.permission = 'prompt';
      down(el);
      await elapse(170);
      await flush();
      // The question stays the hold's, as before: it comes at the hold, not during the press.
      expect(opened()).toBe(0);
      await elapse(30);
      await flush();
      expect(opened()).toBe(1);
      expect(hold.outcome).toBe('denied');

      pipeline.permission = 'denied';
      down(el);
      await elapse(170);
      await flush();
      expect(opened()).toBe(1);
    });

    // WebKit on iOS can ask again after Allow, even where it answers `granted`.
    it('in a browser on iOS, opens nothing during a press', async () => {
      const agent = vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15');
      try {
        openStream();
        const el = await mount();
        down(el);
        await elapse(190);
        await flush();
        expect(opened()).toBe(0);
        await elapse(10);
        await flush();
        expect(pipeline.takes).toHaveLength(1);
        expect(pipeline.takes[0].input.stream).toBeUndefined();
      } finally {
        agent.mockRestore();
      }
    });

    it('on Desktop, opens it during a press only while a take in this page has opened it', async () => {
      Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
      openStream();
      const el = await mount();
      await forgetMicrophone(el);
      expect(opened()).toBe(0);

      // Desktop cannot read the Mac's permission: the first take opens its own, at the hold.
      down(el);
      await elapse(150);
      await flush();
      expect(opened()).toBe(0);
      await elapse(50);
      await flush();
      await elapse(0);
      await flush();
      expect(pipeline.takes.at(-1)!.input.stream).toBeUndefined();
      expect(hold.phase).toBe('listening');
      fireEvent.keyDown(window, { key: 'Escape' });
      await flush();

      // After it, a press opens it ahead of the hold.
      down(el);
      await elapse(150);
      await flush();
      expect(opened()).toBe(1);
      up(el);
      await flush();

      // Refused there (withdrawn in System Settings): the page no longer knows it allowed.
      vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(new DOMException('Blocked', 'NotAllowedError'));
      down(el);
      await elapse(150);
      await flush();
      expect(opened()).toBe(2);
      up(el);
      await flush();
      down(el);
      await elapse(170);
      await flush();
      expect(opened()).toBe(2);
    });

    // Owner, 2026-11-28: after a start, the first hold opened the microphone only at the hold
    // (350 ms, then about 350 ms more for a cold device) and lost its first words.
    it('on Desktop, opens it during a page\'s first press where a take opened it before', async () => {
      Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
      const key = 'avibe.voice.desktopMicOpened';
      try {
        openStream();
        const el = await mouse();
        // This page has opened nothing yet (as after a start): it forgets any earlier take's.
        await forgetMicrophone(el);
        expect(window.localStorage.getItem(key)).toBeNull();
        // An earlier launch opened it: the Mac's answer is kept.
        window.localStorage.setItem(key, '1');
        down(el, 500, 'mouse');
        await elapse(150);
        await flush();
        expect(opened()).toBe(1);
        await elapse(200);
        await flush();
        // The hold takes the stream the press opened, and opens nothing more.
        expect(pipeline.takes.at(-1)!.input.stream).toBeDefined();
        expect(opened()).toBe(1);
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();

        // Refused (withdrawn in System Settings): forgotten, for later pages too.
        vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(new DOMException('Blocked', 'NotAllowedError'));
        down(el, 500, 'mouse');
        await elapse(150);
        await flush();
        expect(opened()).toBe(2);
        up(el);
        await flush();
        expect(window.localStorage.getItem(key)).toBeNull();
        down(el, 500, 'mouse');
        await elapse(170);
        await flush();
        expect(opened()).toBe(2);
        up(el);
        await flush();
      } finally {
        window.localStorage.removeItem(key);
      }
    });

    it('on Desktop, keeps the Mac\'s answer past a microphone missing at a take', async () => {
      Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
      const key = 'avibe.voice.desktopMicOpened';
      openStream();
      const el = await mouse();
      await forgetMicrophone(el);
      window.localStorage.setItem(key, '1');
      pipeline.startError = new DOMException('Missing', 'NotFoundError');
      down(el, 500, 'mouse');
      await elapse(400);
      await flush();
      await elapse(0);
      await flush();
      expect(hold.outcome).toBe('no-device');
      up(el);
      await flush();
      pipeline.startError = null;
      expect(window.localStorage.getItem(key)).toBe('1');
    });

    describe('Desktop macOS microphone authorization marker', () => {
      const setMicMarker = (value: 'authorized' | 'denied' | 'restricted' | 'notDetermined' | undefined) => {
        if (value === undefined) {
          Reflect.deleteProperty(window, '__AVIBE_DESKTOP_MIC__');
        } else {
          Object.defineProperty(window, '__AVIBE_DESKTOP_MIC__', {
            configurable: true,
            writable: false,
            value,
          });
        }
      };

      const mountFreshMouse = async () => {
        vi.resetModules();
        const {
          MOUSE_HOLD_GESTURE: freshMouseGesture,
          useHoldToTalk: useFreshHoldToTalk,
        } = await import('./useHoldToTalk');
        function FreshHarness() {
          const value = useFreshHoldToTalk({
            send,
            onTap,
            gesture: (pointerType) => (pointerType === 'mouse' ? freshMouseGesture : {}),
          });
          useLayoutEffect(() => {
            probe.current = value;
          });
          const { attachSurface, bind } = value;
          return <button type="button" data-testid="held" ref={attachSurface} {...bind} />;
        }
        render(<FreshHarness />);
        await act(async () => undefined); // the ASR status read
        return screen.getByTestId('held');
      };

      it('opens the microphone early on a fresh Desktop page when the marker is authorized', async () => {
        Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
        setMicMarker('authorized');
        openStream();
        expect(window.localStorage.getItem('avibe.voice.desktopMicOpened')).toBeNull();

        const el = await mountFreshMouse();
        down(el, 500, 'mouse');
        await elapse(200);
        await flush();
        expect(opened()).toBe(1);
        await elapse(150);
        await flush();
        expect(pipeline.takes.at(-1)!.input.stream).toBeDefined();
        expect(opened()).toBe(1);
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();
      });

      it.each([
        ['notDetermined', 'notDetermined'],
        ['denied', 'denied'],
        ['restricted', 'restricted'],
        ['absent', undefined],
      ] as const)('keeps today\'s behavior on a fresh Desktop page when the marker is %s', async (_label, marker) => {
        Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
        setMicMarker(marker);
        openStream();
        expect(window.localStorage.getItem('avibe.voice.desktopMicOpened')).toBeNull();

        const el = await mountFreshMouse();
        down(el, 500, 'mouse');
        await elapse(349);
        await flush();
        expect(opened()).toBe(0);
        await elapse(1);
        await flush();
        await elapse(0);
        await flush();
        expect(pipeline.takes.at(-1)!.input.stream).toBeUndefined();
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();
      });

      it('ignores the authorized marker for the rest of the page after a not-allowed refusal', async () => {
        Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
        setMicMarker('authorized');
        openStream();

        const el = await mountFreshMouse();
        // A non-denial failure (missing device) does not invalidate macOS authorization.
        vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(new DOMException('Missing', 'NotFoundError'));
        down(el, 500, 'mouse');
        await elapse(200);
        await flush();
        expect(opened()).toBe(1);
        up(el);
        await flush();

        // Next press still uses the authorized marker; now macOS refuses (withdrawn grant).
        vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(new DOMException('Blocked', 'NotAllowedError'));
        down(el, 500, 'mouse');
        await elapse(200);
        await flush();
        expect(opened()).toBe(2);
        up(el);
        await flush();
        expect(window.localStorage.getItem('avibe.voice.desktopMicOpened')).toBeNull();

        // Subsequent presses ignore the stale snapshot for the rest of this page's life.
        expect(window.__AVIBE_DESKTOP_MIC__).toBe('authorized');
        down(el, 500, 'mouse');
        await elapse(349);
        await flush();
        expect(opened()).toBe(2);
        up(el);
        await flush();
      });

      it('does not affect non-Desktop pages even if the marker property is present', async () => {
        setMicMarker('authorized');
        openStream();
        vi.mocked(navigator.permissions.query).mockRejectedValueOnce(new TypeError('unsupported'));

        const el = await mountFreshMouse();
        down(el, 500, 'mouse');
        await elapse(349);
        await flush();
        expect(opened()).toBe(0);
        up(el);
        await flush();
      });
    });

    it('in a browser, keeps no earlier page\'s answer', async () => {
      const key = 'avibe.voice.desktopMicOpened';
      try {
        openStream();
        const el = await mount();
        await forgetMicrophone(el);
        window.localStorage.setItem(key, '1');
        // A browser whose permission cannot be read: only this page's own take would count.
        vi.mocked(navigator.permissions.query).mockRejectedValueOnce(new TypeError('unsupported'));
        down(el, 500, 'mouse');
        await elapse(170);
        await flush();
        expect(opened()).toBe(0);
        up(el);
        await flush();
      } finally {
        window.localStorage.removeItem(key);
      }
    });

    it('opens nothing for a surface gone while the permission was still being read', async () => {
      openStream();
      let answer!: (status: { state: PermissionState }) => void;
      vi.mocked(navigator.permissions.query).mockImplementationOnce(() => new Promise((resolve) => { answer = resolve as typeof answer; }));
      const el = await mount();
      down(el);
      await elapse(150);
      await flush();
      cleanup();
      await act(async () => answer({ state: 'granted' }));
      await flush();
      expect(opened()).toBe(0);
    });

    it('in the iOS App, leaves the microphone to the App', async () => {
      native.capture.mockReturnValue(true);
      native.permission.mockResolvedValue('granted');
      openStream();
      const el = await mount({ holdSurface: 'composer' });
      new VoiceCaptureTrace('hold').finish('cancelled');
      telemetry.emit.mockClear();

      // Plain tap in the iOS App: counted natively by the App, not in page holdTapsBySurface.
      down(el);
      await elapse(90);
      up(el);
      await flush();

      await holdFor(el);
      expect(opened()).toBe(0);
      expect(pipeline.takes[0].input.stream).toBeUndefined();
      expect(pipeline.takes[0].input.holdStart).toBeUndefined();
      expect(pipeline.takes[0].input.holdSurface).toBeUndefined();

      const flushed = new VoiceCaptureTrace('hold').toEvent('sent');
      expect(flushed).not.toHaveProperty('holdTapsBySurface');
      expect(flushed).not.toHaveProperty('holdStartThresholdMs');
    });

    it.each([
      ['browser', false],
      ['Desktop App', true],
    ] as const)('records applied threshold and plain-click aggregates on %s without per-click telemetry', async (_label, desktop) => {
      const key = 'avibe.voice.desktopMicOpened';
      if (desktop) {
        Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
        window.localStorage.setItem(key, '1');
      }
      try {
        openStream();
        noteAppVoice({ app_hold_start_ms: 100 });
        const el = await mount({
          gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
          holdSurface: 'composer',
        });
        // Start from an empty click batch.
        new VoiceCaptureTrace('hold').finish('cancelled');
        telemetry.emit.mockClear();

        // Three plain mouse clicks (40 ms, 90 ms, 110 ms) + one moved-off press (ignored).
        down(el, 500, 'mouse');
        await elapse(40);
        up(el);
        await flush();

        down(el, 500, 'mouse');
        await elapse(90);
        up(el);
        await flush();

        down(el, 500, 'mouse');
        await elapse(110);
        await flush();
        up(el);
        await flush();

        // A press that moved past slop is not a lifted click.
        down(el, 500, 'mouse');
        await elapse(60);
        move(el, 470);
        await flush();

        // No per-click telemetry emitted.
        expect(telemetry.emit).not.toHaveBeenCalled();

        // Next hold receives the applied threshold, source, and surface on its dictation input.
        down(el, 500, 'mouse');
        await elapse(350);
        await flush();
        expect(pipeline.takes.at(-1)!.input.holdStart).toEqual({ ms: 100, source: 'status' });
        expect(pipeline.takes.at(-1)!.input.holdSurface).toBe('composer');
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();

        // Flushing the trace carries the per-surface click stats and the hold's applied threshold.
        const flushed = new VoiceCaptureTrace('hold');
        flushed.holdSurface('composer');
        flushed.holdStart(100, 'status');
        flushed.finish('sent');
        const event = telemetry.emit.mock.calls.map(([e]) => e).find((e) => e.event === 'capture_trace');
        expect(event).toMatchObject({
          holdSurface: 'composer',
          holdStartThresholdMs: 100,
          holdStartSource: 'status',
          holdTapsBySurface: {
            composer: {
              holdTaps: 3,
              holdTapsOpen: 1,
              holdTapsW50: 2,
              holdTapsW80: 2,
              holdTapsW100: 1,
              holdTapsW120: 0,
              holdTapsMedianMs: 90,
              holdStartThresholdMs: 100,
              holdStartSource: 'status',
            },
          },
        });
        expect(event).not.toHaveProperty('holdTaps');

        // When status sets no override, source is `default` at the mouse's 200 ms.
        noteAppVoice({ app_hold_start_ms: null });
        down(el, 500, 'mouse');
        await elapse(350);
        await flush();
        expect(pipeline.takes.at(-1)!.input.holdStart).toEqual({ ms: 200, source: 'default' });
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();
      } finally {
        window.localStorage.removeItem(key);
      }
    });

    it('uses mouse_hold_start_ms for mouse presses while touch and pen keep app_hold_start_ms, and opens at recognition when >= holdMs', async () => {
      openStream();
      noteAppVoice({ app_hold_start_ms: 100, mouse_hold_start_ms: 180 });
      const el = await mount({
        gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
        holdSurface: 'bot_avatar',
      });
      new VoiceCaptureTrace('hold').finish('cancelled');
      telemetry.emit.mockClear();

      // Mouse uses mouse_hold_start_ms (180 ms), not app_hold_start_ms (100 ms).
      down(el, 500, 'mouse');
      await elapse(179);
      await flush();
      expect(opened()).toBe(0);
      await elapse(1);
      await flush();
      expect(opened()).toBe(1);
      await elapse(170);
      await flush();
      expect(pipeline.takes.at(-1)!.input.holdStart).toEqual({ ms: 180, source: 'mouse_status' });
      expect(pipeline.takes.at(-1)!.input.holdSurface).toBe('bot_avatar');
      fireEvent.keyDown(window, { key: 'Escape' });
      await flush();

      // Touch and pen ignore mouse_hold_start_ms and keep app_hold_start_ms (100 ms).
      for (const pointerType of ['touch', 'pen'] as const) {
        const before = opened();
        down(el, 500, pointerType);
        await elapse(99);
        await flush();
        expect(opened()).toBe(before);
        await elapse(1);
        await flush();
        expect(opened()).toBe(before + 1);
        await elapse(100);
        await flush();
        expect(pipeline.takes.at(-1)!.input.holdStart).toEqual({ ms: 100, source: 'status' });
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();
      }

      // Mouse threshold at or above holdMs (350 ms): no pre-open timer races recognition.
      for (const highMs of [350, 450]) {
        const before = opened();
        noteAppVoice({ app_hold_start_ms: 100, mouse_hold_start_ms: highMs });
        down(el, 500, 'mouse');
        await elapse(349);
        await flush();
        expect(opened()).toBe(before);
        await elapse(1);
        await flush();
        // Take opens its own microphone at recognition; no press stream was pre-opened.
        expect(opened()).toBe(before);
        expect(pipeline.takes.at(-1)!.input.stream).toBeUndefined();
        expect(pipeline.takes.at(-1)!.input.holdStart).toEqual({ ms: highMs, source: 'mouse_status' });
        fireEvent.keyDown(window, { key: 'Escape' });
        await flush();
      }

      // Plain click on bot_avatar tags its clicks under bot_avatar with mouse_status.
      noteAppVoice({ app_hold_start_ms: 100, mouse_hold_start_ms: 200 });
      down(el, 500, 'mouse');
      await elapse(110);
      await flush();
      up(el);
      await flush();
      expect(onTap).toHaveBeenCalledTimes(1);

      const flushed = new VoiceCaptureTrace('hold');
      flushed.holdSurface('composer');
      flushed.holdStart(200, 'mouse_status');
      flushed.finish('sent');
      const event = telemetry.emit.mock.calls.map(([e]) => e).find((e) => e.event === 'capture_trace');
      expect(event).toMatchObject({
        holdSurface: 'composer',
        holdStartThresholdMs: 200,
        holdStartSource: 'mouse_status',
        holdTapsBySurface: {
          bot_avatar: {
            holdTaps: 1,
            holdTapsOpen: 0,
            holdTapsW50: 1,
            holdTapsW80: 1,
            holdTapsW100: 1,
            holdTapsW120: 0,
            holdTapsMedianMs: 110,
            holdStartThresholdMs: 200,
            holdStartSource: 'mouse_status',
          },
        },
      });
      expect(event).not.toHaveProperty('holdTaps');
    });
  });

  it('drops a take shorter than half a second as too short', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(300);
    up(el);
    await flush();
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('too-short');
  });

  it('calls a take that heard nothing too short', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('empty')));
    await flush();
    expect(send).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('too-short');
  });

  // The reliability log (`dictation_finalized`, entry `hold`) says how every hold ended, and
  // tells a microphone that gave nothing apart from a take that was silent.
  const holdLogs = () => telemetry.emit.mock.calls
    .map(([event]) => event as { event: string; entry?: string })
    .filter((event) => event.event === 'dictation_finalized' && event.entry === 'hold');

  it.each([
    ['no_frames', 'no-sound', 'no_frames'],
    ['muted', 'mic-busy', 'muted'],
    ['silence', 'too-short', 'too_short'],
  ] as const)('says a take its microphone delivered as %s is %s, and logs it so', async (delivered, said, logged) => {
    const el = await mount();
    await holdFor(el);
    await elapse(3_000);
    up(el);
    pipeline.takes[0].captureClass.mockReturnValue(delivered);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('empty')));
    await flush();

    expect(hold.outcome).toBe(said);
    expect(holdLogs()).toEqual([expect.objectContaining({
      outcome: logged,
      dictationId: 'take-1',
      captureClass: delivered,
      attemptCount: 1,
    })]);
  });

  it('shows how a take is recorded, and starts the next one live', async () => {
    const el = await mount();
    await holdFor(el);
    await act(async () => pipeline.takes[0].input.onCaptureState?.('no_sound'));
    expect(hold.captureState).toBe('no_sound');
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('empty')));
    await flush();

    await holdFor(el);
    expect(hold.captureState).toBe('live');
  });

  it('logs a sent hold, and a press the microphone refused', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('hello'));
    await flush();
    expect(holdLogs()).toEqual([expect.objectContaining({ outcome: 'sent', dictationId: 'take-1' })]);

    telemetry.emit.mockReset();
    pipeline.permission = 'denied';
    await holdFor(el);
    await flush();
    expect(hold.outcome).toBe('denied');
    expect(holdLogs()).toEqual([expect.objectContaining({ outcome: 'denied' })]);
    expect(holdLogs()[0]).not.toHaveProperty('dictationId');
  });

  it('logs an interrupted hold with its reason', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(3_000);
    up(el);
    pipeline.takes[0].voiced.mockReturnValue(true);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('empty')));
    await flush();
    expect(holdLogs()).toEqual([expect.objectContaining({ outcome: 'interrupted', interruptReason: 'failed', dictationId: 'take-1' })]);
  });

  it('keeps a take that held speech when nothing was recognized, and offers to retry it', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(3_000);
    up(el);
    pipeline.takes[0].voiced.mockReturnValue(true);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('empty')));
    await flush();

    expect(send).not.toHaveBeenCalled();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('failed');
    expect(hold.canRetry).toBe(true);
    expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
  });

  it('says the network dropped again when a retry cannot reach the service, and keeps the take', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('unavailable')));
    await flush();
    expect(hold.interruptReason).toBe('dropped');

    pipeline.takes[0].retry.mockRejectedValueOnce(new VoiceTranscriptionError('unavailable'));
    await act(async () => hold.retry());
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('dropped');
    expect(hold.canRetry).toBe(true);

    await act(async () => hold.retry());
    await flush();
    expect(send).toHaveBeenCalledWith('heard again', { input: 'voice' });
  });

  it('keeps what was heard when the take is cut off, and sends it on request', async () => {
    const el = await mount();
    await holdFor(el);
    await speak('帮我看一下周一', '发布前');
    await act(async () => pipeline.takes[0].reject(new Error('track ended')));
    await flush();

    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('dropped');
    expect(hold.text).toBe('帮我看一下周一发布前');
    up(el);
    expect(send).not.toHaveBeenCalled();

    // A pending take holds the next press back: it belongs to the system.
    down(el);
    await elapse(400);
    expect(pipeline.takes).toHaveLength(1);

    await act(async () => hold.sendInterrupted());
    await flush();
    expect(send).toHaveBeenCalledWith('帮我看一下周一发布前', { input: 'voice' });
    expect(hold.outcome).toBe('sent');
  });

  it('retries a failed transcription from the kept recording, then sends', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('failed')));
    await flush();
    expect(hold.interruptReason).toBe('failed');
    expect(hold.canRetry).toBe(true);

    await act(async () => hold.retry());
    await flush();
    expect(pipeline.takes[0].retry).toHaveBeenCalled();
    expect(send).toHaveBeenCalledWith('heard again', { input: 'voice' });
  });

  it('keeps the text when the send fails, and sends it again on request', async () => {
    send.mockResolvedValueOnce(false);
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('发出去'));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('send-failed');
    expect(hold.text).toBe('发出去');

    await act(async () => hold.sendInterrupted());
    await flush();
    expect(send).toHaveBeenCalledTimes(2);
    expect(hold.outcome).toBe('sent');
  });

  it('reports a refused first permission probe, and tries again on the next hold', async () => {
    pipeline.permission = 'prompt';
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValue(new DOMException('Blocked', 'NotAllowedError'));
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe('denied');
    expect(hold.phase).toBe('idle');
    await holdFor(el);
    expect(hold.outcome).toBe('denied');
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledTimes(2);
    expect(telemetry.emit).toHaveBeenCalledWith(expect.objectContaining({
      event: 'capture_trace', entry: 'hold', mic: 'NotAllowedError', captureClass: 'no_microphone',
    }));
  });

  it('lets an explicit Desktop hold recheck capture despite a stale browser denial', async () => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    pipeline.permission = 'denied';
    const el = await mount();
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    expect(hold.phase).toBe('listening');
    expect(navigator.permissions.query).not.toHaveBeenCalled();
  });

  it('keeps a native permission denial authoritative, including in a Desktop-marked page', async () => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    native.permission.mockResolvedValue('denied');
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe('denied');
    expect(pipeline.takes).toHaveLength(0);
    expect(navigator.permissions.query).not.toHaveBeenCalled();
  });

  it('logs input counts and an origin category without device identities', async () => {
    pipeline.permission = 'prompt';
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValue(new DOMException('private message', 'NotAllowedError'));
    Object.defineProperty(navigator.mediaDevices, 'enumerateDevices', {
      value: vi.fn(async () => [
        { kind: 'audioinput', label: 'private microphone', deviceId: 'private-device', groupId: 'private-group' },
        { kind: 'audiooutput', label: 'private speaker' },
      ]),
    });
    const el = await mount();
    await holdFor(el);
    const trace = telemetry.emit.mock.calls.map(([event]) => event).find((event) => event.event === 'capture_trace');
    expect(trace).toMatchObject({ mic: 'NotAllowedError', audioInputCount: 1, origin: 'loopback' });
    expect(JSON.stringify(trace)).not.toContain('private');
  });

  it('does not replace a later take with an obsolete permission failure', async () => {
    pipeline.permission = 'prompt';
    let refuse!: (error: Error) => void;
    vi.mocked(navigator.mediaDevices.getUserMedia).mockImplementationOnce(() => new Promise((_resolve, reject) => { refuse = reject; }));
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe('asking');
    pipeline.permission = 'granted';
    await holdFor(el);
    expect(hold.phase).toBe('listening');
    await act(async () => refuse(new DOMException('Blocked', 'NotAllowedError')));
    expect(hold.phase).toBe('listening');
    expect(hold.outcome).toBeNull();
  });

  it('does not redisplay a dismissed permission request when its answer arrives', async () => {
    pipeline.permission = 'prompt';
    let refuse!: (error: Error) => void;
    vi.mocked(navigator.mediaDevices.getUserMedia).mockImplementationOnce(() => new Promise((_resolve, reject) => { refuse = reject; }));
    const el = await mount();
    await holdFor(el);
    act(() => hold.dismiss());
    await act(async () => refuse(new DOMException('Blocked', 'NotAllowedError')));
    expect(hold.outcome).toBeNull();
  });

  it.each([
    ['NotFoundError', 'no-device'],
    ['NotReadableError', 'mic-busy'],
    ['AbortError', 'mic-failed'],
  ])('reports %s from the first permission probe as %s', async (name, outcome) => {
    pipeline.permission = 'prompt';
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValue(new DOMException('Unavailable', name));
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe(outcome);
    expect(pipeline.takes).toHaveLength(0);
  });

  it.each([
    ['NotAllowedError', 'denied'],
    ['NotFoundError', 'no-device'],
    ['NotReadableError', 'mic-busy'],
    ['TypeError', 'mic-failed'],
  ])('classifies %s when a Desktop take cannot open as %s and permits a second hold', async (name, outcome) => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    pipeline.permission = 'denied';
    pipeline.startError = new DOMException('Blocked', name);
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe(outcome);
    expect(hold.phase).toBe('idle');
    pipeline.startError = null;
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(2);
    expect(hold.phase).toBe('listening');
  });

  it('reports a Desktop refusal that arrives after the permission alert took the press', async () => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    pipeline.startMs = 5_000;
    pipeline.startError = new DOMException('Blocked', 'NotAllowedError');
    const el = await mount();
    await holdFor(el);
    act(() => window.dispatchEvent(new Event('blur')));
    expect(hold.outcome).toBe('asking');
    await elapse(5_000);
    expect(hold.outcome).toBe('denied');
    expect(hold.phase).toBe('idle');
    expect(send).not.toHaveBeenCalled();
  });

  it.each(['dismiss', 'new-hold', 'cancel'] as const)('ignores a late Desktop refusal after %s', async (action) => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    pipeline.startMs = 5_000;
    pipeline.startError = new DOMException('Blocked', 'NotAllowedError');
    const el = await mount();
    await holdFor(el);
    if (action === 'cancel') {
      fireEvent.keyDown(window, { key: 'Escape' });
    } else {
      act(() => window.dispatchEvent(new Event('blur')));
      if (action === 'dismiss') act(() => hold.dismiss());
      else {
        pipeline.startMs = 0;
        pipeline.startError = null;
        await holdFor(el);
      }
    }
    await elapse(5_000);
    expect(hold.outcome).toBe(action === 'cancel' ? 'cancelled' : null);
    expect(hold.phase).toBe(action === 'new-hold' ? 'listening' : 'idle');
    expect(send).not.toHaveBeenCalled();
  });

  it('lets the permission prompt take the first hold, records the next once allowed, and says why a refused one does nothing', async () => {
    pipeline.permission = 'prompt';
    let allow!: (stream: MediaStream) => void;
    vi.mocked(navigator.mediaDevices.getUserMedia).mockImplementationOnce(() => new Promise((resolve) => {
      allow = resolve;
    }));
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe('asking');
    expect(pipeline.takes).toHaveLength(0);
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalled();

    // The system alert took the press; Allow comes after it ended, and its stream is closed at once.
    fireEvent.pointerCancel(el, { pointerId: 1 });
    const track = { stop: vi.fn() };
    await act(async () => allow({ getTracks: () => [track] } as unknown as MediaStream));
    expect(track.stop).toHaveBeenCalled();

    // iOS Safari can go on answering `prompt` after Allow: the next press records.
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    expect(hold.phase).toBe('listening');
    fireEvent.keyDown(window, { key: 'Escape' });

    pipeline.permission = 'denied';
    await holdFor(el);
    expect(hold.outcome).toBe('denied');
    expect(pipeline.takes).toHaveLength(1);
  });

  it('uses the shell permission probe before the browser Permissions API', async () => {
    native.permission.mockResolvedValue('granted');
    vi.mocked(navigator.permissions.query).mockResolvedValue({ state: 'denied' } as PermissionStatus);
    const el = await mount();

    await holdFor(el);

    expect(native.permission).toHaveBeenCalled();
    expect(navigator.permissions.query).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(1);
  });

  it('lets Android’s recorder own the first hold and its permission prompt', async () => {
    native.android.mockReturnValue(true);
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('prompt');
    const el = await mount();
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    expect(navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it('waits for the compatibility recorder and never asks the WebView for media', async () => {
    native.compatibility.mockReturnValue(true);
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe('mic-failed');
    expect(native.prepare).not.toHaveBeenCalled();
    expect(navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled();
    fireEvent.pointerUp(el, { pointerId: 1 });

    native.android.mockReturnValue(true);
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('prompt');
    window.dispatchEvent(new Event('avibe:android-compat-bridge-ready'));
    expect(native.prepare).toHaveBeenCalledTimes(1);
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    expect(navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it('says the system is asking when its alert takes the press before the microphone opens', async () => {
    // iOS asks again once the microphone has been idle for about a minute, though the query said
    // granted: the alert comes up while the take waits for the microphone, and takes the press.
    pipeline.startMs = 5_000;
    const el = await mount();
    await holdFor(el);
    // Waiting for the microphone: still a press, no speak-now cue yet.
    expect(hold.phase).toBe('pressing');
    fireEvent.pointerCancel(el, { pointerId: 1 });
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(hold.outcome).toBe('asking');
    expect(hold.phase).toBe('idle');

    // The answer arrives after the press ended: the next press is a new take.
    await elapse(5_000);
    pipeline.startMs = 0;
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(2);
    expect(hold.phase).toBe('listening');
  });

  it('says voice is unavailable when the server has no speech service', async () => {
    pipeline.asr.available = false;
    const el = await mount();
    await holdFor(el);
    expect(hold.outcome).toBe('unavailable');
    expect(pipeline.takes).toHaveLength(0);
  });

  // ui/design: composer/voice-consent/*
  it('asks before the first take and opens no microphone until the reader said yes', async () => {
    pipeline.asr.consent = null;
    const el = await mount();
    await holdFor(el);
    expect(voiceConsentAsking()).toBe(true);
    expect(native.permission).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(0);
    expect(hold.outcome).toBeNull();
  });

  // A "no" is recoverable (owner decision, 2026-11-17): the next press asks again, and only a yes
  // lets a later press record.
  it('asks again on a press after a no, and records on the press after Allow', async () => {
    pipeline.asr.consent = 'declined';
    const el = await mount();
    await holdFor(el);
    up(el);
    expect(voiceConsentAsking()).toBe(true);
    expect(hold.outcome).toBeNull();
    expect(native.permission).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(0);

    await act(async () => { await answerVoiceConsent('granted'); });
    closeVoiceConsent();
    await holdFor(el);
    expect(voiceConsentAsking()).toBe(false);
    expect(pipeline.takes).toHaveLength(1);
  });

  it('a second no keeps voice off, and the press after it asks again', async () => {
    pipeline.asr.consent = 'declined';
    const el = await mount();
    await holdFor(el);
    up(el);
    expect(voiceConsentAsking()).toBe(true);
    await act(async () => { await answerVoiceConsent('declined'); });
    closeVoiceConsent();

    await holdFor(el);
    up(el);
    expect(voiceConsentAsking()).toBe(true);
    expect(pipeline.takes).toHaveLength(0);
  });

  it('leaves the press alone while another voice capture holds the microphone', async () => {
    pipeline.captureActive = true;
    const el = await mount();
    await holdFor(el);
    up(el);
    expect(hold.phase).toBe('idle');
    expect(onTap).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(0);
  });

  it('keeps the words, unsent, when the system takes the press and the surface asks to keep them', async () => {
    const el = await mount({ onSystemInterrupt: 'interrupt' });
    await holdFor(el);
    await speak('写到一半');
    await elapse(1_000);
    act(() => {
      window.dispatchEvent(new Event('blur'));
    });
    expect(pipeline.takes[0].finish).toHaveBeenCalled();
    await act(async () => pipeline.takes[0].resolve('写到一半了'));
    await flush();
    expect(send).not.toHaveBeenCalled();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('system');
    expect(hold.text).toBe('写到一半了');
  });

  // Another voice surface claiming the microphone finishes the pipeline without a release.
  it('sends nothing when the take finishes without a release, and keeps its words', async () => {
    const el = await mount();
    await holdFor(el);
    await speak('还没说完');
    await act(async () => pipeline.takes[0].resolve('还没说完'));
    await flush();
    expect(send).not.toHaveBeenCalled();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('system');
    expect(hold.text).toBe('还没说完');
    up(el);
    await flush();
    expect(send).not.toHaveBeenCalled();
  });

  it('cancels at once on Escape, wherever focus is', async () => {
    const el = await mount();
    await holdFor(el);
    await speak('算了');
    act(() => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    });
    await flush();
    expect(pipeline.takes[0].shelve).toHaveBeenCalled();
    expect(hold.outcome).toBe('cancelled');
    up(el);
    expect(send).not.toHaveBeenCalled();
  });

  // The card's × while the words are finalized (ui/design: composer/hold-mobile/f-settling).
  it.each([
    { how: 'the card’s ×', kept: true, outcome: 'kept' },
    { how: 'the card’s ×', kept: false, outcome: 'cancelled' },
    { how: 'Esc', kept: true, outcome: 'kept' },
  ] as const)('stops waiting for the words on $how: the card closes, nothing is ever sent, and the take is $outcome', async ({ how, kept, outcome }) => {
    pipeline.keepOnSetAside = kept;
    const el = await mount();
    await holdFor(el);
    await speak('帮我看一下', '周一');
    // While it records there is nothing to stop waiting for: release sends, sliding up cancels.
    expect(hold.cancelSettling).toBeNull();
    await elapse(4_000);
    up(el);
    expect(hold.phase).toBe('settling');

    if (how === 'Esc') {
      act(() => {
        window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
      });
    } else {
      act(() => hold.cancelSettling!());
    }
    await flush();
    const take = pipeline.takes[0];
    expect(take.setAside).toHaveBeenCalledOnce();
    expect(take.abort).not.toHaveBeenCalled();
    expect(hold.phase).toBe('idle');
    expect(hold.cancelSettling).toBeNull();
    expect(hold.outcome).toBe(outcome);
    expect([hold.text, hold.stash]).toEqual(['', '']);
    expect(native.notify).toHaveBeenCalledWith('warning');

    // Words that arrive after the cancel, partial or final, are never sent.
    await act(async () => take.resolve('帮我看一下周一的发布'));
    await elapse(10_000);
    await flush();
    expect(send).not.toHaveBeenCalled();
    expect(hold.phase).toBe('idle');
  });

  it('stops waiting for a retry of a cut-off take the same way', async () => {
    const el = await mount();
    await holdFor(el);
    await elapse(4_000);
    up(el);
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('unavailable')));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.cancelSettling).toBeNull();

    pipeline.takes[0].retry.mockReturnValueOnce(new Promise(() => undefined));
    await act(async () => hold.retry());
    expect(hold.phase).toBe('settling');
    act(() => hold.cancelSettling!());
    await flush();
    expect(pipeline.takes[0].setAside).toHaveBeenCalledOnce();
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('kept');
    expect(send).not.toHaveBeenCalled();
  });

  it('offers no way to stop once the words are on their way as a message', async () => {
    let accept!: (ok: boolean) => void;
    send.mockImplementationOnce(() => new Promise((resolve) => {
      accept = resolve;
    }));
    const el = await mount();
    await holdFor(el);
    await elapse(4_000);
    up(el);
    expect(hold.cancelSettling).not.toBeNull();
    await act(async () => pipeline.takes[0].resolve('发出去'));
    await flush();
    expect(send).toHaveBeenCalledWith('发出去', { input: 'voice' });
    expect(hold.phase).toBe('settling');
    expect(hold.cancelSettling).toBeNull();
    act(() => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    });
    expect(pipeline.takes[0].setAside).not.toHaveBeenCalled();

    await act(async () => accept(true));
    await flush();
    expect(hold.outcome).toBe('sent');
  });

  it('starts a new take with an empty transcript, not the words the last one sent', async () => {
    const el = await mount();
    await holdFor(el);
    await speak('第一句');
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect(hold.outcome).toBe('sent');

    await holdFor(el);
    expect(hold.phase).toBe('listening');
    expect([hold.text, hold.stash]).toEqual(['', '']);
  });

  // A composer on a touchscreen laptop gets a mouse and a finger: each press holds by its own numbers.
  it('reads the gesture and canHold for the pointer that pressed', async () => {
    const canHold = vi.fn((pointerType: string) => pointerType !== 'pen');
    const el = await mount({
      canHold,
      gesture: (pointerType) => (pointerType === 'mouse' ? { holdMs: 500, cancel: 'leave', cancelPx: 16, uncancelPx: 0 } : {}),
    });

    down(el, 500, 'mouse');
    await elapse(300);
    expect(hold.phase).toBe('pressing');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');
    // A mouse cancels by leaving the box (16 px out), not by sliding up.
    el.getBoundingClientRect = () => ({ left: 0, top: 400, right: 200, bottom: 600, width: 200, height: 200, x: 0, y: 400, toJSON: () => ({}) });
    move(el, 420);
    expect(hold.phase).toBe('listening');
    move(el, 500, 217);
    expect(hold.phase).toBe('armed');
    up(el, 500);
    await flush();
    expect(hold.outcome).toBe('cancelled');

    await holdFor(el);
    expect(hold.phase).toBe('listening');
    up(el);
    await flush();

    down(el, 500, 'pen');
    await elapse(600);
    expect(hold.phase).not.toBe('listening');
    expect(canHold.mock.calls.map(([type]) => type)).toEqual(['mouse', 'touch', 'pen']);
  });

  it('keeps the right-click menu when idle, and takes it only while a press is live', async () => {
    const el = await mount();
    expect(fireEvent.contextMenu(el)).toBe(true);
    down(el);
    expect(fireEvent.contextMenu(el)).toBe(false);
    await elapse(300);
    await flush();
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');
    expect(fireEvent.contextMenu(el)).toBe(false);
  });

  it('measures the half-second floor from the microphone opening, not from the hold', async () => {
    pipeline.startMs = 900;
    const el = await mount();
    await holdFor(el);
    await elapse(900);
    await flush();
    await elapse(50);
    up(el);
    await flush();
    expect(pipeline.takes[0].finish).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('too-short');
  });
});

// The main Bot's center with a live hold (ui/design: mobile/workbench-tab/team): a tap
// opens the conversation exactly once, however the press went.
describe('the main Bot center', () => {
  const onClick = vi.fn();
  function Center() {
    const value = useHoldToTalk({ send, onTap: onClick });
    return <MobileBotCenter avatar={null} name="Vibey" label="Vibey" unread={0} running={false} onClick={onClick} hold={value.bind} />;
  }
  const tap = async (el: HTMLElement) => {
    down(el);
    await elapse(100);
    up(el);
    fireEvent.click(el, { detail: 1 });
  };
  beforeEach(() => onClick.mockReset());

  it('opens the conversation once for a tap the hold answered', async () => {
    render(<Center />);
    await act(async () => undefined);
    await tap(screen.getByRole('button', { name: 'Vibey' }));
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('still opens it while another recorder holds the microphone', async () => {
    pipeline.captureActive = true;
    render(<Center />);
    await act(async () => undefined);
    await tap(screen.getByRole('button', { name: 'Vibey' }));
    expect(pipeline.takes).toHaveLength(0);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('opens it from the keyboard', async () => {
    render(<Center />);
    await act(async () => undefined);
    fireEvent.click(screen.getByRole('button', { name: 'Vibey' }), { detail: 0 });
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});


// In the iOS App the App recognises the hold itself (lib/nativeVoiceHold): it times the touch,
// gives the haptic at the threshold and has the microphone open from touch-down. The page names
// where, and takes the take at the App's word; its own recognition stays the fallback.
describe('a hold the iOS App recognises', () => {
  const viewport = (content: string | null) => {
    document.querySelector('meta[name="viewport"]')?.remove();
    if (content === null) return;
    const meta = document.createElement('meta');
    meta.setAttribute('name', 'viewport');
    meta.setAttribute('content', content);
    document.head.append(meta);
  };
  /** The harness in an App that recognises holds, its button a box at y 470–530. */
  async function mountFollowed(options: Partial<HoldToTalkOptions> = {}) {
    native.hold.mockReturnValue(true);
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('granted');
    const el = await mount(options);
    el.getBoundingClientRect = () => new DOMRect(0, 470, 300, 60);
    // Nothing lies over the button: a touch in its box reaches it.
    document.elementFromPoint = () => el;
    // The microphone's answer, a frame, and the App's answer to the list.
    await flush();
    await elapse(20);
    await flush();
    return el;
  }
  const namedSurfaces = () => native.surfaces.mock.calls.at(-1)?.[0] ?? [];
  const surfaceId = () => namedSurfaces()[0].id;
  const say = (event: { phase: string; take: string; surface?: string; step?: string }) => act(() => {
    for (const listener of [...native.holdListeners]) listener(event);
  });

  beforeEach(() => viewport('width=device-width, initial-scale=1.0, viewport-fit=cover'));
  afterEach(() => viewport(null));

  it('names its surface where a hold may record now, with the finger\'s threshold', async () => {
    await mountFollowed();
    expect(native.surfaces).toHaveBeenLastCalledWith([{ id: expect.stringMatching(/^[A-Za-z0-9_-]{1,64}$/), x: 0, y: 470, width: 300, height: 60 }], 200);
  });

  // A surface whose owner asks that a touch open no microphone (the main Bot's button, when the
  // instance says so): the App is told with the surface.
  it('names its surface as starting at recognition when its owner asks for that', async () => {
    await mountFollowed({ startsAtRecognition: () => true });
    expect(native.surfaces).toHaveBeenLastCalledWith([{ id: expect.any(String), x: 0, y: 470, width: 300, height: 60, start: 'recognition' }], 200);
    cleanup();
    await elapse(20);
    native.surfaces.mockClear();
    await mountFollowed({ startsAtRecognition: () => false });
    expect(native.surfaces).toHaveBeenLastCalledWith([{ id: expect.any(String), x: 0, y: 470, width: 300, height: 60 }], 200);
  });

  it('names none while voice may not record there: no consent, no microphone answer, or a press it would not take', async () => {
    pipeline.asr.consent = null;
    await mountFollowed();
    expect(native.surfaces.mock.calls.every(([surfaces]) => surfaces.length === 0)).toBe(true);
    cleanup();
    await elapse(20);

    pipeline.asr.consent = 'granted';
    native.surfaces.mockClear();
    const el = await mountFollowed({ canHold: () => false });
    expect(native.surfaces.mock.calls.every(([surfaces]) => surfaces.length === 0)).toBe(true);
    // And the press is the system's, as before.
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(0);
    cleanup();
    await elapse(20);

    native.surfaces.mockClear();
    native.hold.mockReturnValue(true);
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('prompt');
    const asking = await mount();
    asking.getBoundingClientRect = () => new DOMRect(0, 470, 300, 60);
    document.elementFromPoint = () => asking;
    await flush();
    await elapse(20);
    expect(native.surfaces.mock.calls.every(([surfaces]) => surfaces.length === 0)).toBe(true);
  });

  it('takes the take at the App\'s word, with nothing awaited, and shows the card at once', async () => {
    // The take's audio reaches the page a while after the cue.
    pipeline.startMs = 300;
    const el = await mountFollowed();
    native.impact.mockClear();
    native.permission.mockClear();
    const pressedAt = Date.now();
    down(el);
    await elapse(190);
    expect(hold.phase).toBe('pressing');
    expect(pipeline.takes).toHaveLength(0);

    // The App's word comes before the page's own timer. Within it, synchronously (not awaited
    // here, so nothing queued has run): the take is the App's, taken, with no consent read, no
    // permission read and no request in between.
    const id = surfaceId();
    act(() => {
      for (const listener of [...native.holdListeners]) listener({ phase: 'recognised', take: 'n1', surface: id });
    });
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toEqual({ adopt: 'n1' });
    // A take the App recorded says no miss.
    expect(pipeline.takes[0].input.holdMiss).toBeUndefined();
    expect(pipeline.takes[0].input.pressedAt).toBe(pressedAt);
    expect(pipeline.takes[0].start).toHaveBeenCalledTimes(1);
    expect(native.permission).not.toHaveBeenCalled();
    expect(native.reject).not.toHaveBeenCalled();
    // The card comes with the App's haptic, not when the audio has arrived.
    expect(hold.phase).toBe('listening');

    // The page's own timer does not start another, and gives no haptic of its own.
    await elapse(400);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(hold.phase).toBe('listening');
    expect(native.impact).not.toHaveBeenCalledWith('medium');

    await speak('你好');
    expect(hold.phase).toBe('recording');
    await elapse(400);
    up(el);
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
    await act(async () => pipeline.takes[0].resolve('你好'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);
    expect(hold.outcome).toBe('sent');
    expect(native.reject).not.toHaveBeenCalled();
  });

  it('runs the take from its cue: what was said before the audio arrived is not a slip', async () => {
    pipeline.startMs = 300;
    const el = await mountFollowed();
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    // Released 550 ms after the cue, 250 ms after the take's audio reached the page.
    await elapse(550);
    await flush();
    up(el);
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
    expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
  });

  it('waits a moment past its own threshold for the App, then recognises the hold itself', async () => {
    const el = await mountFollowed();
    down(el);
    await elapse(200);
    await flush();
    expect(pipeline.takes).toHaveLength(0);
    expect(hold.phase).toBe('pressing');

    await elapse(NATIVE_HOLD_GRACE_MS);
    await flush();
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    // Its own start, as in an App that does not recognise holds.
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    // The trace says the App followed it and never answered.
    expect(pipeline.takes[0].input.holdMiss).toBe('unanswered');
    expect(hold.phase).toBe('listening');
    expect(native.impact).toHaveBeenCalledWith('medium');

    // The App's word after that is too late: its take is refused, not a second one.
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    expect(pipeline.takes).toHaveLength(1);
    expect(native.reject).toHaveBeenCalledWith('n1');
  });

  it('refuses native hold adoption when the deferred voice runtime chunk is still cold', async () => {
    const loadedSpy = vi.spyOn(voiceRuntimeLoader, 'getLoadedVoiceRuntime').mockReturnValue(null);
    try {
      const el = await mountFollowed();
      down(el);
      await elapse(100);
      await say({ phase: 'recognised', take: 'n-cold', surface: surfaceId() });
      expect(native.reject).toHaveBeenCalledWith('n-cold');
      expect(pipeline.takes).toHaveLength(0);
      // Finger lifts cleanly before hold threshold: no leaked mic or wedged phase.
      up(el);
      expect(hold.phase).toBe('idle');
    } finally {
      loadedSpy.mockRestore();
    }
  });

  it('takes the App\'s take while its own checks are still being read: nothing of its own has started', async () => {
    const el = await mountFollowed();
    // A busy page: its timer runs before the App's word arrives, and its microphone read is slow.
    let answer!: (state: PermissionState) => void;
    native.permission.mockReturnValue(new Promise<PermissionState>((resolve) => { answer = resolve; }));
    down(el);
    await elapse(200 + NATIVE_HOLD_GRACE_MS);
    await flush();
    expect(pipeline.takes).toHaveLength(0);

    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toEqual({ adopt: 'n1' });
    expect(native.reject).not.toHaveBeenCalled();

    // The read's answer starts nothing more.
    await act(async () => answer('granted'));
    await flush();
    await elapse(0);
    expect(pipeline.takes).toHaveLength(1);
    expect(hold.phase).toBe('listening');
  });

  it('does not take the App\'s word for a mouse press, which holds longer than a finger', async () => {
    const el = await mountFollowed({ gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}) });
    down(el, 500, 'mouse');
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    expect(pipeline.takes).toHaveLength(0);
    expect(native.reject).toHaveBeenCalledWith('n1');
    expect(hold.phase).toBe('pressing');
  });

  it('refuses the App\'s take when voice may no longer record: consent taken back since the surface was named', async () => {
    const el = await mountFollowed();
    down(el);
    await elapse(150);
    act(() => { noteVoiceStatus({ available: true, consent: 'declined' }); });
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    expect(pipeline.takes).toHaveLength(0);
    expect(native.reject).toHaveBeenCalledWith('n1');
  });

  it('has the App drop a take the surface went away before the page had', async () => {
    pipeline.startMs = 300;
    const el = await mountFollowed();
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    cleanup();
    expect(native.reject).toHaveBeenCalledWith('n1');
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
  });

  it('does not wait for the App on a press it does not follow', async () => {
    const el = await mountFollowed();
    // Above the box the App was given.
    down(el, 100);
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
  });

  it('recognises the hold itself, at its own threshold, when the App cannot open the microphone', async () => {
    const el = await mountFollowed();
    down(el);
    await elapse(60);
    await say({ phase: 'failed', take: 'n1', surface: surfaceId(), step: 'activate:561017449' });
    // Not a hold yet, and maybe a tap: nothing starts on the App's word alone.
    expect(pipeline.takes).toHaveLength(0);
    expect(hold.phase).toBe('pressing');
    await elapse(140);
    await flush();
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    // The trace says why the App did not record it.
    expect(pipeline.takes[0].input.holdMiss).toBe('failed');
  });

  it('refuses a hold the page does not see: no press, a press that already ended, or a take in the way', async () => {
    const el = await mountFollowed();
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    expect(native.reject).toHaveBeenLastCalledWith('n1');

    // A tap the App counted as a hold (the surface was told late).
    down(el);
    await elapse(150);
    up(el);
    await say({ phase: 'recognised', take: 'n2', surface: surfaceId() });
    expect(native.reject).toHaveBeenLastCalledWith('n2');
    expect(onTap).toHaveBeenCalledTimes(1);
    expect(pipeline.takes).toHaveLength(0);
    expect(hold.phase).toBe('idle');
  });

  it('has the App drop a take the press ended before the page had it', async () => {
    // Plain release at 300 ms (< 500 ms): drops the native take and converts to a tap (no too-short note).
    pipeline.startMs = 300;
    const el = await mountFollowed();
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    await elapse(100);
    up(el);
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(native.reject).toHaveBeenCalledWith('n1');
    expect(hold.outcome).toBeNull();
    expect(onTap).toHaveBeenCalledTimes(1);
    expect(send).not.toHaveBeenCalled();

    // Plain release at 550 ms (>= 500 ms) while still opening: drops the native take as too-short.
    onTap.mockClear();
    pipeline.startMs = 600;
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n2', surface: surfaceId() });
    await elapse(350);
    up(el);
    expect(pipeline.takes[1].abort).toHaveBeenCalled();
    expect(native.reject).toHaveBeenCalledWith('n2');
    expect(hold.outcome).toBe('too-short');
    expect(onTap).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it('starts the take itself when the App no longer has the one it recognised, the finger still down', async () => {
    const el = await mountFollowed();
    native.impact.mockClear();
    pipeline.startError = Object.assign(new Error('native voice capture did not start'), { name: NATIVE_HOLD_GONE });
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    pipeline.startError = null;
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(2);
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(pipeline.takes[1].input.nativeCapture).toBe(true);
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');
    // The page's own cue, once its microphone is open.
    expect(native.impact.mock.calls.map(([style]) => style)).toEqual(['medium']);
    await speak('还在');
    await elapse(600);
    up(el);
    expect(pipeline.takes[1].finish).toHaveBeenCalledTimes(1);
  });

  // On a surface that takes the press for itself the App is not told of the finger's moves,
  // so the slides' haptics are the page's for every hold, the App's own too.
  it('gives the slide haptics of a hold the App recognised itself: rigid into cancel, soft back', async () => {
    const el = await mountFollowed();
    native.impact.mockClear();
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    await elapse(0);
    await flush();
    await speak('不要了');
    // The cue itself was the App's.
    expect(native.impact).not.toHaveBeenCalled();
    // Move onto the Cancel target directly above the surface center, then back home.
    const cancelTarget = hold.geo!.t.cancel;
    move(el, hold.geo!.rootBottom - cancelTarget.b, hold.geo!.rootLeft + cancelTarget.x);
    expect(hold.phase).toBe('armed');
    move(el, 500, 150);
    expect(hold.phase).toBe('recording');
    expect(native.impact.mock.calls.map(([style]) => style)).toEqual(['rigid', 'soft']);
    expect(native.selection).not.toHaveBeenCalled();
  });

  it('keeps a press\'s surface to its end, whatever a new press would be told', async () => {
    // As a composer: no hold once its field is focused, which a press may itself bring about.
    let open = true;
    const el = await mountFollowed({ canHold: () => open });
    down(el);
    open = false;
    await elapse(20);
    // Not taken back under the finger: the App would stop following this press.
    expect(namedSurfaces()).toHaveLength(1);
    await elapse(170);
    await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
    expect(pipeline.takes).toHaveLength(1);
    expect(native.reject).not.toHaveBeenCalled();
  });

  it('takes its surface back while a take is finalized, and names it again after', async () => {
    const el = await mountFollowed();
    const id = surfaceId();
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: id });
    await elapse(0);
    await flush();
    await speak('你好');
    // Still its own surface while the take records: the App follows no press during a take.
    await elapse(600);
    expect(namedSurfaces()).toHaveLength(1);
    up(el);
    expect(hold.phase).toBe('settling');
    await elapse(20);
    expect(namedSurfaces()).toEqual([]);
    // A press now is the pending take's, not a hold.
    await say({ phase: 'recognised', take: 'n2', surface: id });
    expect(native.reject).toHaveBeenLastCalledWith('n2');

    await act(async () => pipeline.takes[0].resolve('你好'));
    await flush();
    expect(hold.phase).toBe('idle');
    await elapse(20);
    expect(namedSurfaces()).toEqual([{ id, x: 0, y: 470, width: 300, height: 60 }]);
  });

  it('re-names its native hold surface and adopts a new iOS hold once words have left for a slow server send', async () => {
    let settleFirst!: (ok: boolean) => void;
    send
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }))
      .mockResolvedValueOnce(true);
    const el = await mountFollowed({ keep: () => ({ target: 'ses_a' }) });
    const id = surfaceId();
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n1', surface: id });
    await elapse(0);
    await flush();
    await speak('第一句');
    await elapse(600);
    up(el);
    expect(hold.phase).toBe('settling');
    await elapse(20);
    // Still finalizing transcription: native surface stays unregistered.
    expect(namedSurfaces()).toEqual([]);

    // Transcription completes and words leave for the server (POST /messages delayed 10 s).
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);
    await elapse(20);
    expect(namedSurfaces()).toEqual([{ id, x: 0, y: 470, width: 300, height: 60 }]);

    // 2 s later, finger presses again while n1's send is still in flight -> App adopts n2 cleanly.
    await elapse(2_000);
    down(el);
    await elapse(200);
    await say({ phase: 'recognised', take: 'n2', surface: id });
    await elapse(0);
    await flush();
    expect(native.reject).not.toHaveBeenCalledWith('n2');
    expect(pipeline.takes).toHaveLength(2);
    expect(pipeline.takes[1].input.nativeCapture).toEqual({ adopt: 'n2' });
    expect(hold.phase).toBe('listening');

    await act(async () => settleFirst(true));
    await flush();
    expect(pipeline.takes[0].landed).toHaveBeenCalledOnce();
    expect(hold.phase).toBe('listening');
  });

  // The off switch (`audio_asr.app_hold`): with it off the page behaves as it did before the App
  // recognised holds, in the same App build.
  it('names nothing and holds as before while the instance has the App\'s recognition turned off', async () => {
    pipeline.asr.appHold = false;
    const el = await mountFollowed();
    expect(native.surfaces.mock.calls.every(([surfaces]) => surfaces.length === 0)).toBe(true);
    native.impact.mockClear();
    down(el);
    // Its own threshold, with no wait for the App, its own start, and its own cue.
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    // The trace says why the App did not follow it.
    expect(pipeline.takes[0].input.holdMiss).toBe('off');
    expect(hold.phase).toBe('listening');
    expect(native.impact).toHaveBeenCalledWith('medium');
    up(el);
    cleanup();
    await elapse(20);

    // Turned on again: the next page that reads the status names its surface.
    pipeline.asr.appHold = true;
    native.surfaces.mockClear();
    await mountFollowed();
    expect(namedSurfaces()).toHaveLength(1);
  });

  it('names nothing in an App that does not recognise holds, and holds as before', async () => {
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('granted');
    const el = await mount();
    el.getBoundingClientRect = () => new DOMRect(0, 470, 300, 60);
    await elapse(20);
    expect(native.surfaces).not.toHaveBeenCalled();
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
  });

  // Contract (`voiceHold` 4+): vibration and `live` arrive when first real audio arrives.
  // The card appears at `recognised`, says "Starting the microphone…" only if `live` has not
  // arrived after 300 ms, and switches to listening at `live`.
  // Runs with VOICE_HOLD_STARTING_CARD on so the gated code stays fully tested.
  describe('voiceHold 4+ starting state and pre-audio interruption', () => {
    beforeEach(() => {
      native.startingCard = true;
    });
    const holdLogs = () => telemetry.emit.mock.calls
      .map(([event]) => event)
      .filter((event) => event.event === 'dictation_finalized' && event.entry === 'hold');

    it('never shows the starting state when live arrives at 100 ms', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      await elapse(100);
      await say({ phase: 'live', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      // Past the 300 ms window: still listening, never starting.
      await elapse(350);
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      await speak('你好');
      expect(hold.phase).toBe('recording');
      await elapse(250);
      up(el);
      expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
      await act(async () => pipeline.takes[0].resolve('你好'));
      await flush();
      expect(send).toHaveBeenCalledWith('你好', { input: 'voice' });
      expect(hold.outcome).toBe('sent');
    });

    it('shows the starting state after 300 ms without live, then switches to listening on live', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      await elapse(299);
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      await elapse(1);
      expect(hold.phase).toBe('starting');
      expect(hold.micStarting).toBe(true);
      expect(hold.seconds).toBe(0);

      // Clock waits for live rather than counting microphone startup time.
      await elapse(1_200);
      expect(hold.phase).toBe('starting');
      expect(hold.seconds).toBe(0);

      // A stale live for another take is ignored.
      await say({ phase: 'live', take: 'other', surface: surfaceId() });
      expect(hold.phase).toBe('starting');

      await say({ phase: 'live', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      await elapse(1_100);
      expect(hold.seconds).toBe(1);
      await speak('开麦了');
      expect(hold.phase).toBe('recording');
      up(el);
      await act(async () => pipeline.takes[0].resolve('开麦了'));
      await flush();
      expect(send).toHaveBeenCalledWith('开麦了', { input: 'voice' });
    });

    it('ends with no-sound and never sends or reports a network drop when released before live', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      await elapse(350);
      expect(hold.phase).toBe('starting');

      up(el);
      expect(pipeline.takes[0].finish).not.toHaveBeenCalled();
      expect(pipeline.takes[0].abort).toHaveBeenCalled();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(hold.interruptReason).toBeNull();
      expect(send).not.toHaveBeenCalled();
      expect(holdLogs()).toEqual([expect.objectContaining({ outcome: 'no_frames', dictationId: 'take-1' })]);
    });

    it('reports mic-interrupted and shows no-sound when interrupted before live or before any audio', async () => {
      // 1) Native capture ended as `interrupted` before `live` (voiceHold 4+).
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed({ onSystemInterrupt: 'interrupt' });
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      await elapse(350);
      expect(hold.phase).toBe('starting');

      pipeline.takes[0].captureClass.mockReturnValue('no_frames');
      await act(async () => pipeline.takes[0].reject(nativeCaptureEndedError('interrupted')));
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(hold.interruptReason).toBeNull();
      expect(send).not.toHaveBeenCalled();
      expect(holdLogs()).toEqual([
        expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-1' }),
      ]);

      // 2) System interruption (blur) before `live` also shows no-sound, never dropped.
      telemetry.emit.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n2', surface: surfaceId() });
      await elapse(350);
      expect(hold.phase).toBe('starting');
      act(() => { window.dispatchEvent(new Event('blur')); });
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(hold.interruptReason).toBeNull();
      expect(send).not.toHaveBeenCalled();
      expect(holdLogs()).toEqual([
        expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-2' }),
      ]);

      // 3) Even on voiceHold 3, a native take that ends as `interrupted` before any audio is
      //    classed mic-interrupted (not dropped) and shows no-sound.
      telemetry.emit.mockClear();
      native.holdLive.mockReturnValue(false);
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n3', surface: surfaceId() });
      await elapse(100);
      pipeline.takes[2].captureClass.mockReturnValue('no_frames');
      await act(async () => pipeline.takes[2].reject(nativeCaptureEndedError('interrupted')));
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(holdLogs()).toEqual([
        expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-3' }),
      ]);

      // 4) Zeros delivered while still awaiting live -> dictation rejects as empty/silence ->
      //    must still show no-sound and log mic-interrupted, never blame user with too-short (Finding 1).
      telemetry.emit.mockClear();
      native.holdLive.mockReturnValue(true);
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n4-zeros', surface: surfaceId() });
      await elapse(350);
      expect(hold.phase).toBe('starting');
      pipeline.takes[3].captureClass.mockReturnValue('silence');
      pipeline.takes[3].voiced.mockReturnValue(false);
      await act(async () => pipeline.takes[3].reject(new VoiceTranscriptionError('empty')));
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(holdLogs()).toEqual([
        expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-4' }),
      ]);

      // 5) Ended by the App with any native end reason (`route`) before audio on voiceHold 3 -> no-sound (Ruling 6).
      telemetry.emit.mockClear();
      native.holdLive.mockReturnValue(false);
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n5-route', surface: surfaceId() });
      await elapse(100);
      pipeline.takes[4].captureClass.mockReturnValue('no_frames');
      await act(async () => pipeline.takes[4].reject(nativeCaptureEndedError('route')));
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(holdLogs()).toEqual([
        expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-5' }),
      ]);

      // 6) A start that never answered (`!started`) on voiceHold 3 keeps `mic-failed`, never an interrupted card (Ruling 6).
      telemetry.emit.mockClear();
      pipeline.startMs = 500;
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n6-unstarted', surface: surfaceId() });
      await elapse(50);
      pipeline.takes[5].captureClass.mockReturnValue('no_microphone');
      await act(async () => pipeline.takes[5].reject(nativeCaptureEndedError('interrupted')));
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('mic-failed');
      pipeline.startMs = 0;

      // 7) Native interruption AFTER audio arrived keeps words under `system` (not `dropped`).
      telemetry.emit.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n7', surface: surfaceId() });
      await elapse(100);
      await speak('刚才说到一半');
      pipeline.takes[6].captureClass.mockReturnValue('sound');
      pipeline.takes[6].voiced.mockReturnValue(true);
      await act(async () => pipeline.takes[6].reject(nativeCaptureEndedError('interrupted')));
      await flush();
      expect(hold.phase).toBe('interrupted');
      expect(hold.interruptReason).toBe('system');
      expect(hold.text).toBe('刚才说到一半');
      expect(holdLogs()).toEqual([
        expect.objectContaining({ outcome: 'interrupted', interruptReason: 'system', dictationId: 'take-7' }),
      ]);
    });

    it('leaves voiceHold 3 unchanged (never enters starting without live)', async () => {
      native.holdLive.mockReturnValue(false);
      const el = await mountFollowed();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      await elapse(600);
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);

      up(el);
      expect(hold.phase).toBe('settling');
      expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
      await act(async () => pipeline.takes[0].resolve('第三版'));
      await flush();
      expect(send).toHaveBeenCalledWith('第三版', { input: 'voice' });
      expect(hold.outcome).toBe('sent');
    });

    it('supports sliding to lock and sliding to cancel while starting', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();

      // Slide to lock while starting: silent while sliding onto Lock (Ruling 9), locks with NO
      // vibration (Ruling 2), keeps micStarting until live arrives, then vibrates ONCE at live.
      native.notify.mockClear();
      native.impact.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      await elapse(300);
      expect(hold.phase).toBe('starting');
      expect(hold.micStarting).toBe(true);
      expect(hold.awaitingLive).toBe(true);

      const lockTarget = hold.geo!.t.lock;
      const lockY = hold.geo!.rootBottom - lockTarget.b;
      const lockX = hold.geo!.rootLeft + lockTarget.x;
      move(el, lockY, lockX);
      expect(hold.over).toBe('lock');
      expect(hold.phase).toBe('starting');
      up(el, lockY, lockX);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(true);
      expect(hold.awaitingLive).toBe(true);
      expect(hold.seconds).toBe(0);
      expect(native.impact).not.toHaveBeenCalled();
      expect(native.notify).not.toHaveBeenCalledWith('success');

      // Clock waits for `live` even while locked with the finger up; `live` leaves starting and vibrates once.
      await elapse(1_200);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(true);
      expect(hold.seconds).toBe(0);

      await say({ phase: 'live', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      expect(native.impact).toHaveBeenCalledWith('medium');

      await elapse(1_100);
      expect(hold.seconds).toBe(1);
      await speak('锁定说话');
      act(() => { hold.sendLocked(); });
      await act(async () => pipeline.takes[0].resolve('锁定说话'));
      await flush();
      expect(send).toHaveBeenCalledWith('锁定说话', { input: 'voice' });

      // Slide to lock BEFORE the 300 ms grace: enters starting at 300 ms while locked, then leaves on live.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-early-lock', surface: surfaceId() });
      await elapse(100);
      move(el, lockY, lockX);
      up(el, lockY, lockX);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(true);
      await elapse(200);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(true);
      await say({ phase: 'live', take: 'n-early-lock', surface: surfaceId() });
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      // Cleanly cancel the locked take before checking slide-to-cancel below.
      act(() => { hold.cancelLocked(); });
      act(() => { hold.dismiss(); });

      // Slide to cancel while starting: arms cancel, returns to starting if slid back, cancels on release.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n2', surface: surfaceId() });
      await elapse(300);
      expect(hold.phase).toBe('starting');

      const cancelTarget = hold.geo!.t.cancel;
      const cancelY = hold.geo!.rootBottom - cancelTarget.b;
      const cancelX = hold.geo!.rootLeft + cancelTarget.x;
      move(el, cancelY, cancelX);
      expect(hold.phase).toBe('armed');
      move(el, 500, 150);
      expect(hold.phase).toBe('starting');

      move(el, cancelY, cancelX);
      expect(hold.phase).toBe('armed');
      up(el, cancelY, cancelX);
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('cancelled');
      expect(pipeline.takes[2].abort).toHaveBeenCalled();
    });

    it('switches to drawing 4e (no_sound) at 5 s without ending, recovers cleanly at 7 s without clock jump, releases at 6 s with no-sound note, and runs 4:30/5:00 cap when locked (Rules 11-13)', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();

      // 1) At 4.9 s still `starting` ("正在开麦…"); at 5 s switches to drawing 4e (`listening` + `captureState: 'no_sound'`, clock at 5 s);
      //    real audio at 7 s restores listening card with NO clock jump and gives one vibration (when locked/page-started).
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-5s-live', surface: surfaceId() });
      await elapse(0);
      await flush();
      await elapse(4_900);
      expect(hold.phase).toBe('starting');
      expect(hold.micStarting).toBe(true);
      expect(hold.captureState).toBe('live');
      expect(hold.seconds).toBe(0);

      await elapse(100);
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(true);
      expect(hold.captureState).toBe('no_sound');
      expect(hold.seconds).toBe(5);
      expect(pipeline.takes[0].abort).not.toHaveBeenCalled();

      // Sound arrives at 7 s: switches back to ordinary listening card, clock stays at 7 (no jump back to 0).
      await elapse(2_000);
      expect(hold.seconds).toBe(7);
      await say({ phase: 'live', take: 'n-5s-live', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.awaitingLive).toBe(false);
      expect(hold.captureState).toBe('live');
      expect(hold.seconds).toBe(7);
      await elapse(1_000);
      expect(hold.seconds).toBe(8);
      up(el);
      await act(async () => pipeline.takes[0].resolve('七秒后出声'));
      await flush();
      expect(send).toHaveBeenCalledWith('七秒后出声', { input: 'voice' });

      // 1b) Locked and no sound until 7 s: at 5 s shows drawing 4e, at 7 s `live` gives ONE vibration, ordinary listening card, no clock jump.
      native.impact.mockClear();
      native.notify.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-lock-7s', surface: surfaceId() });
      await elapse(0);
      await flush();
      await elapse(300);
      const lockTarget = hold.geo!.t.lock;
      const lockY = hold.geo!.rootBottom - lockTarget.b;
      const lockX = hold.geo!.rootLeft + lockTarget.x;
      move(el, lockY, lockX);
      up(el, lockY, lockX);
      expect(hold.phase).toBe('locked');
      expect(native.notify).not.toHaveBeenCalledWith('success');
      await elapse(4_600);
      expect(hold.micStarting).toBe(true);
      expect(hold.captureState).toBe('live');
      await elapse(100);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(true);
      expect(hold.captureState).toBe('no_sound');
      expect(hold.seconds).toBe(5);
      await elapse(2_000);
      expect(hold.seconds).toBe(7);
      await say({ phase: 'live', take: 'n-lock-7s', surface: surfaceId() });
      expect(hold.phase).toBe('locked');
      expect(hold.awaitingLive).toBe(false);
      expect(hold.captureState).toBe('live');
      expect(hold.seconds).toBe(7);
      expect(native.impact).toHaveBeenCalledTimes(1);
      expect(native.impact).toHaveBeenCalledWith('medium');
      act(() => hold.cancelLocked());
      act(() => hold.dismiss());

      // 2) Held and released at 6 s without sound -> closes mic and shows `no-sound` note (never sends).
      send.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-release-6s', surface: surfaceId() });
      await elapse(6_000);
      expect(hold.phase).toBe('listening');
      expect(hold.captureState).toBe('no_sound');
      expect(hold.seconds).toBe(6);
      up(el);
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(pipeline.takes.at(-1)!.abort).toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();

      // 3) Locked and left alone with no sound: warning at 4:30 (270 s), ends at 5:00 (300 s) with mic closed and `no-sound` note.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-lock-cap', surface: surfaceId() });
      await elapse(0);
      await flush();
      await elapse(300);
      move(el, lockY, lockX);
      up(el, lockY, lockX);
      await elapse(4_700);
      expect(hold.phase).toBe('locked');
      expect(hold.captureState).toBe('no_sound');
      expect(hold.seconds).toBe(5);
      // 4:30 warning (270 s from recognised).
      await elapse(265_000);
      expect(hold.phase).toBe('locked');
      expect(hold.seconds).toBe(270);
      // 5:00 cap (300 s from recognised) closes the microphone and ends with `no-sound`.
      await elapse(30_000);
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(pipeline.takes.at(-1)!.abort).toHaveBeenCalled();

      // 4) Locked with `live` at 2 s (before 5 s): 5:00 cap still counts from `live`.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-cap', surface: surfaceId() });
      await elapse(300);
      move(el, lockY, lockX);
      up(el, lockY, lockX);
      await elapse(1_700);
      await say({ phase: 'live', take: 'n-cap', surface: surfaceId() });
      expect(hold.seconds).toBe(0);
      await elapse(299_000);
      expect(hold.phase).toBe('locked');
      await elapse(1_250);
      expect(hold.phase).toBe('settling');
      expect(pipeline.takes.at(-1)!.finish).toHaveBeenCalledTimes(1);
    });

    it('keeps the clock and 5:00 cap running after NATIVE_HOLD_GONE past 5 s while locked, and handles 5 s over Cancel and back', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();

      // 1) Locked take hits 5 s (no_sound) before `start()` answers, then `start()` rejects with `gone`:
      //    replacement take inherits `alreadyNoSound`, replaces the stale clock interval, warns at 4:30, and closes at 5:00.
      try {
        pipeline.startMs = 5_500;
        pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });
        down(el);
        await elapse(200);
        await say({ phase: 'recognised', take: 'n-gone-5s', surface: surfaceId() });
        await elapse(300);
        const lockTarget = hold.geo!.t.lock;
        const lockY = hold.geo!.rootBottom - lockTarget.b;
        const lockX = hold.geo!.rootLeft + lockTarget.x;
        move(el, lockY, lockX);
        up(el, lockY, lockX);
        expect(hold.phase).toBe('locked');
        expect(hold.micStarting).toBe(true);

        // At 5.0 s from `recognised`, 5 s timer switches to drawing 4e and starts the clock; awaitingLive stays true (Rule 14).
        await elapse(4_700);
        expect(hold.phase).toBe('locked');
        expect(hold.micStarting).toBe(false);
        expect(hold.awaitingLive).toBe(true);
        expect(hold.captureState).toBe('no_sound');
        expect(hold.seconds).toBe(5);

        // At 5.5 s, adoption fails with `gone`; page starts replacement take already in `no_sound` with awaitingLive still true.
        pipeline.startError = null;
        pipeline.startMs = 200;
        await elapse(500);
        await flush();
        expect(pipeline.takes).toHaveLength(2);
        expect(hold.phase).toBe('locked');
        expect(hold.awaitingLive).toBe(true);
        expect(hold.captureState).toBe('no_sound');
        expect(hold.seconds).toBe(5);

        await elapse(200);
        await flush();
        // 4:30 warning (270 s from original `recognised`: 5.7 s elapsed + 264.5 s = 270.2 s).
        await elapse(264_500);
        expect(hold.phase).toBe('locked');
        expect(hold.awaitingLive).toBe(true);
        expect(hold.seconds).toBe(270);
        // 5:00 cap (300 s from original `recognised`) closes the replacement microphone.
        await elapse(30_000);
        expect(hold.phase).toBe('idle');
        expect(hold.awaitingLive).toBe(false);
        expect(hold.outcome).toBe('no-sound');
        expect(pipeline.takes[1].abort).toHaveBeenCalled();
      } finally {
        pipeline.startMs = 0;
        pipeline.startError = null;
      }

      // 2) Finger held over Cancel past 5 s, then slid back home: stays `armed` over Cancel,
      //    returns to `listening` (drawing 4e, NOT `starting`) with silent slide (Ruling 9), and gives `no-sound` on release.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-cancel-5s', surface: surfaceId() });
      await elapse(0);
      await flush();
      await elapse(300);
      expect(hold.phase).toBe('starting');

      const cancelTarget = hold.geo!.t.cancel;
      const cancelY = hold.geo!.rootBottom - cancelTarget.b;
      const cancelX = hold.geo!.rootLeft + cancelTarget.x;
      native.impact.mockClear();
      move(el, cancelY, cancelX);
      expect(hold.phase).toBe('armed');
      expect(hold.micStarting).toBe(true);
      expect(native.impact).not.toHaveBeenCalled();

      await elapse(4_700);
      expect(hold.phase).toBe('armed');
      expect(hold.micStarting).toBe(false);
      expect(hold.captureState).toBe('no_sound');
      expect(hold.seconds).toBe(5);

      move(el, 500, 150);
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      expect(hold.captureState).toBe('no_sound');
      expect(native.impact).not.toHaveBeenCalled();

      await elapse(1_000);
      expect(hold.seconds).toBe(6);
      up(el);
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(pipeline.takes.at(-1)!.abort).toHaveBeenCalled();
    });

    it('counts the 500 ms minimum from recognised and never drops words on the card as too-short or no-sound (Ruling 3)', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();

      // 1) `live` at 150 ms after recognised, released at 550 ms after recognised (400 ms after live): SENT!
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-min', surface: surfaceId() });
      await elapse(150);
      await say({ phase: 'live', take: 'n-min', surface: surfaceId() });
      await elapse(400);
      up(el);
      expect(hold.phase).toBe('settling');
      expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
      await act(async () => pipeline.takes[0].resolve('好的'));
      await flush();
      expect(send).toHaveBeenCalledWith('好的', { input: 'voice' });

      // 2) Words arrive on the card even without `live` (locked take): Send delivers them, never no-sound.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-words', surface: surfaceId() });
      await elapse(350);
      expect(hold.phase).toBe('starting');
      const lockTarget = hold.geo!.t.lock;
      const lockY = hold.geo!.rootBottom - lockTarget.b;
      const lockX = hold.geo!.rootLeft + lockTarget.x;
      move(el, lockY, lockX);
      up(el, lockY, lockX);
      expect(hold.phase).toBe('locked');
      expect(hold.awaitingLive).toBe(true);
      await speak('已经在卡片上了');
      expect(hold.awaitingLive).toBe(false);
      expect(hold.micStarting).toBe(false);
      act(() => { hold.sendLocked(); });
      expect(pipeline.takes[1].finish).toHaveBeenCalledTimes(1);
      await act(async () => pipeline.takes[1].resolve('已经在卡片上了'));
      await flush();
      expect(send).toHaveBeenCalledWith('已经在卡片上了', { input: 'voice' });
    });

    it('applies the starting rule and first-audio vibration to page-started takes inside the App on voiceHold 4 (Ruling 1)', async () => {
      native.holdLive.mockReturnValue(true);
      native.impact.mockClear();
      const el = await mountFollowed();
      // Press outside the named box so the App does not follow it and the page starts the take itself.
      down(el, 100);
      await elapse(200);
      await flush();
      await elapse(0);
      await flush();
      expect(pipeline.takes).toHaveLength(1);
      expect(pipeline.takes[0].input.nativeCapture).toBe(true);
      // Card appears at start, NO vibration at captureStart answer.
      expect(hold.phase).toBe('listening');
      expect(hold.awaitingLive).toBe(true);
      expect(native.impact).not.toHaveBeenCalledWith('medium');

      // All-zero level does not trigger live; after 300 ms the card says starting.
      act(() => { pipeline.takes[0].input.onLevel?.(0); });
      await elapse(300);
      expect(hold.phase).toBe('starting');
      expect(hold.micStarting).toBe(true);

      // First non-zero audio triggers live and vibrates ONCE.
      act(() => { pipeline.takes[0].input.onAudio?.(); });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      expect(native.impact).toHaveBeenCalledTimes(1);
      expect(native.impact).toHaveBeenCalledWith('medium');

      await speak('从页面开麦');
      await elapse(600);
      up(el, 100);
      await act(async () => pipeline.takes[0].resolve('从页面开麦'));
      await flush();
      expect(send).toHaveBeenCalledWith('从页面开麦', { input: 'voice' });

      // Page-started take released before first non-zero audio ends with no-sound.
      down(el, 100);
      await elapse(200);
      await flush();
      await elapse(350);
      expect(hold.phase).toBe('starting');
      up(el, 100);
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      expect(send).toHaveBeenCalledTimes(1);
    });

    it('preserves starting timer across NATIVE_HOLD_GONE fallback and ignores stale live for the gone take (Finding 5)', async () => {
      native.holdLive.mockReturnValue(true);
      native.impact.mockClear();
      const el = await mountFollowed();
      pipeline.startMs = 100;
      pipeline.startError = Object.assign(new Error('native voice capture did not start'), { name: NATIVE_HOLD_GONE });
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-gone', surface: surfaceId() });
      pipeline.startError = null;
      pipeline.startMs = 1_500;
      await elapse(100);
      await flush();
      // Replacement take started by page, old take aborted.
      expect(pipeline.takes).toHaveLength(2);
      expect(pipeline.takes[0].abort).toHaveBeenCalled();
      expect(pipeline.takes[1].input.nativeCapture).toBe(true);
      // Stale live for the gone take is ignored.
      await say({ phase: 'live', take: 'n-gone', surface: surfaceId() });
      // 200 ms later (300 ms total since original recognised): enters starting even while start() is still opening!
      await elapse(200);
      expect(hold.phase).toBe('starting');
      expect(hold.micStarting).toBe(true);
      // Released while replacement is still opening before audio: no-sound (not too-short).
      up(el);
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('no-sound');
      pipeline.startMs = 0;
    });

    it('enforces awaitingLive guard in cancelLocked, slow-tap vs startingShown guard, and App Lock while starting', async () => {
      native.holdLive.mockReturnValue(true);

      // 1) cancelLocked while starting (after start() resolved): aborts, never calls finish().
      const el = await mountFollowed();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-lock-cancel', surface: surfaceId() });
      await elapse(300);
      const lockTarget = hold.geo!.t.lock;
      move(el, hold.geo!.rootBottom - lockTarget.b, hold.geo!.rootLeft + lockTarget.x);
      up(el, hold.geo!.rootBottom - lockTarget.b, hold.geo!.rootLeft + lockTarget.x);
      expect(hold.phase).toBe('locked');
      expect(hold.awaitingLive).toBe(true);
      act(() => { hold.cancelLocked(); });
      expect(pipeline.takes[0].finish).not.toHaveBeenCalled();
      expect(pipeline.takes[0].abort).toHaveBeenCalled();
      expect(hold.outcome).toBe('cancelled');
      act(() => { hold.dismiss(); });

      // 2) Slow-tap rule before 300 ms starting grace (< 500 ms total, startingShown === false) converts to tap.
      onTap.mockClear();
      telemetry.emit.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-slow-tap', surface: surfaceId() });
      await elapse(100);
      up(el);
      expect(onTap).toHaveBeenCalledTimes(1);
      expect(hold.outcome).toBeNull();
      expect(holdLogs()).toEqual([expect.objectContaining({ outcome: 'hold_tap' })]);

      // 3) Once startingShown === true (custom 100 ms hold + 300 ms grace = 400 ms < 500 ms), release is no-sound, NOT tap.
      cleanup();
      await elapse(20);
      onTap.mockClear();
      const shortEl = await mountFollowed({ gesture: { holdMs: 100 } });
      down(shortEl);
      await elapse(100);
      await say({ phase: 'recognised', take: 'n-shown-guard', surface: surfaceId() });
      await elapse(300);
      expect(hold.phase).toBe('starting');
      up(shortEl);
      expect(onTap).not.toHaveBeenCalled();
      expect(hold.outcome).toBe('no-sound');

      // 4) App Lock while starting ends silently without outcome (revisions < 100 so later App Lock suite stays monotonic).
      down(shortEl);
      await elapse(100);
      await say({ phase: 'recognised', take: 'n-applock', surface: surfaceId() });
      await elapse(300);
      expect(hold.phase).toBe('starting');
      act(() => {
        Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: 10, locked: true } });
        window.dispatchEvent(new Event('avibe:voice-lock'));
      });
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBeNull();
      expect(pipeline.takes.at(-1)!.abort).toHaveBeenCalled();
      act(() => {
        Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: 11, locked: false } });
        window.dispatchEvent(new Event('avibe:voice-lock'));
      });
    });

    it('preserves earlier words and recordings after Cancel + Undo when replacement gets no sound or ends pre-audio (Rules 7 & 11-13)', async () => {
      const lockLive = async (words: string) => {
        native.holdLive.mockReturnValue(true);
        const el = await mountFollowed({ onSystemInterrupt: 'interrupt' });
        down(el);
        await elapse(200);
        await say({ phase: 'recognised', take: `n-u-${pipeline.takes.length}`, surface: surfaceId() });
        await elapse(100);
        await say({ phase: 'live', take: `n-u-${pipeline.takes.length - 1}`, surface: surfaceId() });
        const lockTarget = hold.geo!.t.lock;
        const lockY = hold.geo!.rootBottom - lockTarget.b;
        const lockX = hold.geo!.rootLeft + lockTarget.x;
        move(el, lockY, lockX);
        up(el, lockY, lockX);
        if (words) await speak(words);
        await elapse(4_000);
        return el;
      };

      // 1) Undo-resume with words on card, then no audio: stays locked in drawing 4e at 5 s (no 10 s close, no buzz),
      //    tapping Send at 6 s sends the earlier words cleanly, and leaving it until 5:00 cap keeps them as interrupted.
      await lockLive('前面的话');
      act(() => hold.cancelLocked());
      await elapse(500);
      native.impact.mockClear();
      native.notify.mockClear();
      act(() => hold.undoCancel());
      await elapse(400);
      await flush();
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(true);
      expect(hold.awaitingLive).toBe(true);
      expect(native.notify).not.toHaveBeenCalledWith('success');
      await elapse(4_600);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.captureState).toBe('no_sound');
      expect(hold.text).toBe('前面的话');
      expect(native.impact).not.toHaveBeenCalled();
      // Tap Send at 6 s: sends earlier words, closes replacement mic, nothing lost.
      await elapse(1_000);
      act(() => hold.sendLocked());
      await flush();
      expect(send).toHaveBeenCalledWith('前面的话', { input: 'voice' });
      expect(pipeline.takes[1].abort).toHaveBeenCalled();
      cleanup();
      await elapse(20);

      // 2) Undo-resume of a take without preview (priorPromise + priorTakes), then no audio until 5:00 cap:
      //    does not close at 10 s, never aborts prior take, keeps resolved text as interrupted at 5:00 cap.
      pipeline.takes = [];
      send.mockClear();
      await lockLive('');
      act(() => hold.cancelLocked());
      await elapse(500);
      act(() => hold.undoCancel());
      await elapse(400);
      await act(async () => pipeline.takes[0].resolve('先前说的一大段'));
      await flush();
      await elapse(9_700);
      await flush();
      expect(hold.phase).toBe('locked');
      expect(hold.captureState).toBe('no_sound');
      expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
      // Reaching 5:00 cap keeps the earlier words as interrupted (`cap`).
      await elapse(290_000);
      await flush();
      expect(hold.phase).toBe('interrupted');
      expect(hold.interruptReason).toBe('cap');
      expect(hold.text).toBe('先前说的一大段');
      expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
      expect(pipeline.takes[1].abort).toHaveBeenCalled();
      cleanup();
      await elapse(20);

      // 3) Prior failed offline (cases a to d + pre-audio App end + timer), on BOTH voiceHold 4 and 3:
      //    detaches the failed prior take to pending voice items (never aborts it) and shows the ordinary note,
      //    while own Cancel (5 s) and App Lock still abort (delete) it.
      const setupFailedPrior = async (live4: boolean, startMs = 0, failCode: string | null = 'connection') => {
        cleanup();
        await elapse(20);
        pipeline.takes = [];
        pipeline.startMs = 0;
        native.holdLive.mockReturnValue(live4);
        const el = await mountFollowed({ onSystemInterrupt: 'interrupt' });
        down(el);
        await elapse(200);
        await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
        await elapse(50);
        if (live4) await say({ phase: 'live', take: 'n1', surface: surfaceId() });
        const l = hold.geo!.t.lock;
        move(el, hold.geo!.rootBottom - l.b, hold.geo!.rootLeft + l.x);
        up(el, hold.geo!.rootBottom - l.b, hold.geo!.rootLeft + l.x);
        await elapse(4_000);
        act(() => hold.cancelLocked());
        await elapse(300);
        pipeline.startMs = startMs;
        act(() => hold.undoCancel());
        await elapse(50);
        await flush();
        if (failCode) {
          await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError(failCode)));
          await flush();
        }
        pipeline.takes[1].canRetry.mockReturnValue(false);
        pipeline.takes[1].captureClass.mockReturnValue('no_frames');
        return pipeline.takes[1];
      };

      for (const live4 of [true, false]) {
        const tag = live4 ? 'v4' : 'v3';
        // a) Undo, then Send / Edit / blur before start answered -> detached, not aborted.
        for (const action of ['send', 'edit', 'blur'] as const) {
          await setupFailedPrior(live4, 2_000);
          if (action === 'send') act(() => hold.sendLocked());
          else if (action === 'edit') act(() => hold.editLocked());
          else act(() => { window.dispatchEvent(new Event('blur')); });
          await flush();
          expect(hold.phase, `${tag} a-${action}`).toBe('idle');
          expect(pipeline.takes[0].detach, `${tag} a-${action}`).toHaveBeenCalledTimes(1);
          expect(pipeline.takes[0].abort, `${tag} a-${action}`).not.toHaveBeenCalled();
        }
        // b) Undo, then mic refused/busy or App ends before start answered -> detached, not aborted.
        let resumed = await setupFailedPrior(live4, 2_000);
        await act(async () => resumed.reject(Object.assign(new Error('busy'), { name: 'NotReadableError' })));
        await flush();
        expect(hold.outcome, `${tag} b-busy`).toBe('mic-busy');
        expect(pipeline.takes[0].detach, `${tag} b-busy`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} b-busy`).not.toHaveBeenCalled();

        resumed = await setupFailedPrior(live4, 2_000);
        await act(async () => resumed.reject(nativeCaptureEndedError('interrupted')));
        await flush();
        expect(hold.phase, `${tag} b-app-end`).toBe('idle');
        expect(pipeline.takes[0].detach, `${tag} b-app-end`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} b-app-end`).not.toHaveBeenCalled();

        // c) Undo, no audio, then Send / Edit / blur -> detached, not aborted.
        for (const action of ['send', 'edit', 'blur'] as const) {
          resumed = await setupFailedPrior(live4);
          if (action === 'send') act(() => hold.sendLocked());
          else if (action === 'edit') act(() => hold.editLocked());
          else act(() => { window.dispatchEvent(new Event('blur')); });
          await flush();
          await act(async () => resumed.reject(new VoiceTranscriptionError('empty')));
          await flush();
          expect(hold.phase, `${tag} c-${action}`).toBe('idle');
          expect(pipeline.takes[0].detach, `${tag} c-${action}`).toHaveBeenCalledTimes(1);
          expect(pipeline.takes[0].abort, `${tag} c-${action}`).not.toHaveBeenCalled();
        }
        // d) Undo, mic live, silent, tap Send -> detached, not aborted.
        resumed = await setupFailedPrior(live4);
        resumed.captureClass.mockReturnValue('silence');
        act(() => resumed.input.onAudio?.());
        act(() => hold.sendLocked());
        await act(async () => resumed.reject(new VoiceTranscriptionError('empty')));
        await flush();
        expect(hold.outcome, `${tag} d-silent`).toBe('too-short');
        expect(pipeline.takes[0].detach, `${tag} d-silent`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} d-silent`).not.toHaveBeenCalled();

        // Started resumed take ended by App before audio -> no-sound note, prior detached, not aborted.
        resumed = await setupFailedPrior(live4);
        await act(async () => resumed.reject(nativeCaptureEndedError('interrupted')));
        await flush();
        expect(hold.phase, `${tag} app-end-started`).toBe('idle');
        expect(hold.outcome, `${tag} app-end-started`).toBe('no-sound');
        expect(pipeline.takes[0].detach, `${tag} app-end-started`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} app-end-started`).not.toHaveBeenCalled();

        // Own Cancel (+ 5 s) still aborts (deletes) the failed prior recording.
        await setupFailedPrior(live4);
        act(() => hold.cancelLocked());
        await elapse(5_100);
        expect(pipeline.takes[0].abort, `${tag} own-cancel`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].detach, `${tag} own-cancel`).not.toHaveBeenCalled();
      }

      // 5 s no-sound transition while prior transcription is still pending: switches to drawing 4e
      // (clearing starting), and when Send is tapped after prior fails, detaches failed prior and ends with no-sound.
      const pendingResumed = await setupFailedPrior(true, 0, null);
      await elapse(5_100);
      await flush();
      expect(pendingResumed.abort).not.toHaveBeenCalled();
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(true);
      expect(hold.captureState).toBe('no_sound');
      await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('connection')));
      await flush();
      act(() => hold.sendLocked());
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.awaitingLive).toBe(false);
      expect(hold.outcome).toBe('no-sound');
      expect(pipeline.takes[0].detach).toHaveBeenCalledTimes(1);
      expect(pipeline.takes[0].abort).not.toHaveBeenCalled();

      // App Lock still deletes (aborts) the prior take on a running undo-resumed take.
      await setupFailedPrior(true, 0, 'connection');
      act(() => {
        Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: 20, locked: true } });
        window.dispatchEvent(new Event('avibe:voice-lock'));
      });
      await flush();
      expect(hold.phase).toBe('idle');
      expect(pipeline.takes[0].abort).toHaveBeenCalledTimes(1);
      expect(pipeline.takes[0].detach).not.toHaveBeenCalled();
      act(() => {
        Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: 21, locked: false } });
        window.dispatchEvent(new Event('avibe:voice-lock'));
      });
      pipeline.startMs = 0;
      cleanup();
      await elapse(20);

      // 4) Undo-resume on voiceHold 4 with audio arriving vibrates ONCE at first non-zero audio.
      pipeline.takes = [];
      await lockLive('第一段');
      act(() => hold.cancelLocked());
      await elapse(500);
      native.impact.mockClear();
      native.notify.mockClear();
      act(() => hold.undoCancel());
      await elapse(400);
      await flush();
      expect(native.notify).not.toHaveBeenCalledWith('success');
      expect(native.impact).not.toHaveBeenCalled();
      act(() => pipeline.takes[1].input.onAudio?.());
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      expect(native.impact).toHaveBeenCalledTimes(1);
      expect(native.impact).toHaveBeenCalledWith('medium');
    });

    it('vibrates at live even while finger is over Cancel (Ruling 9), handles startLocked native vs WebKit (Ruling 10), preserves locked/armed across gone (Finding 7), and never turns <500 ms with words into a tap', async () => {
      // 1) Page-started take: sliding onto Cancel before live is silent; first audio vibrates `medium` while over Cancel.
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();
      down(el, 100);
      await elapse(200);
      await flush();
      await elapse(350);
      native.impact.mockClear();
      const cancelTarget = hold.geo!.t.cancel;
      const cancelY = hold.geo!.rootBottom - cancelTarget.b;
      const cancelX = hold.geo!.rootLeft + cancelTarget.x;
      move(el, cancelY, cancelX);
      expect(hold.phase).toBe('armed');
      expect(native.impact).not.toHaveBeenCalled();
      act(() => pipeline.takes[0].input.onAudio?.());
      expect(native.impact).toHaveBeenCalledTimes(1);
      expect(native.impact).toHaveBeenCalledWith('medium');
      up(el, cancelY, cancelX);
      cleanup();
      await elapse(20);

      // 2) startLocked native on voiceHold 4: no success buzz at start, medium buzz on first audio.
      pipeline.takes = [];
      native.impact.mockClear();
      native.notify.mockClear();
      await mountFollowed();
      await act(async () => { await hold.startLocked(); });
      await elapse(50);
      await flush();
      expect(hold.phase).toBe('locked');
      expect(hold.awaitingLive).toBe(true);
      expect(native.notify).not.toHaveBeenCalledWith('success');
      act(() => pipeline.takes[0].input.onAudio?.());
      expect(hold.awaitingLive).toBe(false);
      expect(native.impact).toHaveBeenCalledWith('medium');
      cleanup();
      await elapse(20);

      // 3) startLocked WebKit inside App on voiceHold 4 (no native permission): keeps today's success vibration at start (Ruling 10).
      pipeline.takes = [];
      native.impact.mockClear();
      native.notify.mockClear();
      native.hold.mockReturnValue(true);
      native.holdLive.mockReturnValue(true);
      native.capture.mockReturnValue(true);
      native.permission.mockResolvedValue(null);
      vi.mocked(navigator.permissions.query).mockRejectedValueOnce(new TypeError('unsupported'));
      await mount();
      await act(async () => { await hold.startLocked(); });
      await elapse(50);
      await flush();
      expect(hold.phase).toBe('locked');
      expect(pipeline.takes[0].input.nativeCapture).toBeUndefined();
      expect(native.notify).toHaveBeenCalledWith('success');
      cleanup();
      await elapse(20);

      // 4) `gone` while finger is over Cancel stays `armed` (Finding 7), and `gone` while locked stays `locked`.
      pipeline.takes = [];
      const el2 = await mountFollowed();
      pipeline.startMs = 100;
      pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });
      down(el2);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-gone-armed', surface: surfaceId() });
      pipeline.startError = null;
      pipeline.startMs = 1_000;
      const c2 = hold.geo!.t.cancel;
      move(el2, hold.geo!.rootBottom - c2.b, hold.geo!.rootLeft + c2.x);
      expect(hold.phase).toBe('armed');
      await elapse(100);
      await flush();
      expect(hold.phase).toBe('armed');
      up(el2, hold.geo!.rootBottom - c2.b, hold.geo!.rootLeft + c2.x);

      pipeline.takes = [];
      pipeline.startMs = 100;
      pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });
      down(el2);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-gone-locked', surface: surfaceId() });
      pipeline.startError = null;
      pipeline.startMs = 1_000;
      const l2 = hold.geo!.t.lock;
      move(el2, hold.geo!.rootBottom - l2.b, hold.geo!.rootLeft + l2.x);
      up(el2, hold.geo!.rootBottom - l2.b, hold.geo!.rootLeft + l2.x);
      expect(hold.phase).toBe('locked');
      await elapse(100);
      await flush();
      expect(pipeline.takes).toHaveLength(2);
      expect(hold.phase).toBe('locked');
      pipeline.startMs = 0;
      cleanup();
      await elapse(20);

      // 5) Release under 500 ms WITH words on the card is NOT converted to a tap (`!hasHeard` guard in shortPlainRelease).
      pipeline.takes = [];
      native.holdLive.mockReturnValue(false);
      native.hold.mockReturnValue(false);
      native.capture.mockReturnValue(false);
      onTap.mockClear();
      send.mockClear();
      const browserEl = await mount();
      down(browserEl);
      await elapse(200);
      await flush();
      await elapse(0);
      await flush();
      await elapse(150);
      await speak('嗯');
      up(browserEl);
      await flush();
      expect(onTap).not.toHaveBeenCalled();
      expect(hold.phase).toBe('settling');
      await act(async () => pipeline.takes[0].resolve('嗯'));
      await flush();
      expect(send).toHaveBeenCalledWith('嗯', { input: 'voice' });
    });
  });

  // Off-switch (`VOICE_HOLD_STARTING_CARD = false`): shows rc16's card on every surface and
  // version (including App 97.1 `voiceHold` 4), keeps `mic-interrupted` telemetry, keeps words
  // on the card from ever being dropped, gives no second vibration, and preserves Ruling 7.
  describe('hold card off-switch (VOICE_HOLD_STARTING_CARD = false) matches rc16', () => {
    const holdLogs = () => telemetry.emit.mock.calls
      .map(([event]) => event)
      .filter((event) => event.event === 'dictation_finalized' && event.entry === 'hold');

    it('gives a voiceHold 4 followed hold rc16 card, no starting state, no 10s end, no second vibration, and never drops words on card', async () => {
      // Simulate App 97.1 (`voiceHold` 4) with the off-switch at its shipped `false` default.
      native.holdLive.mockReturnValue(true);
      expect(native.startingCard).toBe(false);
      const el = await mountFollowed();
      native.impact.mockClear();
      native.notify.mockClear();

      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      expect(native.impact).not.toHaveBeenCalled();

      // Past 300 ms and past 10 s without `live`: stays in rc16 listening (no starting words, no 10 s timeout).
      await elapse(400);
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      await elapse(10_500);
      expect(hold.phase).toBe('listening');
      expect(hold.outcome).toBeNull();
      expect(pipeline.takes[0].abort).not.toHaveBeenCalled();

      // When App 97.1 vibrates and sends `live`, the page gives NO second vibration.
      await say({ phase: 'live', take: 'n1', surface: surfaceId() });
      expect(hold.phase).toBe('listening');
      expect(native.impact).not.toHaveBeenCalled();
      expect(native.notify).not.toHaveBeenCalled();

      await speak('直接发');
      up(el);
      await act(async () => pipeline.takes[0].resolve('直接发'));
      await flush();
      expect(send).toHaveBeenCalledWith('直接发', { input: 'voice' });

      // Release under 500 ms WITH words on the card is sent, never dropped or turned into a tap.
      send.mockClear();
      onTap.mockClear();
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n2', surface: surfaceId() });
      await elapse(150);
      await speak('好的');
      up(el);
      expect(onTap).not.toHaveBeenCalled();
      expect(hold.phase).toBe('settling');
      await act(async () => pipeline.takes[1].resolve('好的'));
      await flush();
      expect(send).toHaveBeenCalledWith('好的', { input: 'voice' });
    });

    it('keeps locked hold, page-started holds, startLocked, and gone fallback matching rc16 on voiceHold 4', async () => {
      native.holdLive.mockReturnValue(true);
      const el = await mountFollowed();
      native.impact.mockClear();
      native.notify.mockClear();

      // 1) Locked before `live` on voiceHold 4: rc16 success haptic on lock, no second buzz on `live`, no starting or 10 s timeout.
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-lock', surface: surfaceId() });
      const lockTarget = hold.geo!.t.lock;
      const lockY = hold.geo!.rootBottom - lockTarget.b;
      const lockX = hold.geo!.rootLeft + lockTarget.x;
      move(el, lockY, lockX);
      up(el, lockY, lockX);
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      expect(native.notify).toHaveBeenCalledWith('success');
      native.impact.mockClear();
      native.notify.mockClear();
      await elapse(10_500);
      expect(hold.phase).toBe('locked');
      await say({ phase: 'live', take: 'n-lock', surface: surfaceId() });
      expect(native.impact).not.toHaveBeenCalled();
      expect(native.notify).not.toHaveBeenCalled();
      act(() => hold.cancelLocked());
      act(() => hold.dismiss());

      // 2) Page-started take on unfollowed surface: card and `medium` vibration on start(), no `onAudio`, no starting.
      native.impact.mockClear();
      pipeline.startMs = 400;
      down(el, 100);
      await elapse(200);
      await flush();
      // Still pressing while captureStart is in flight (rc16 behavior).
      expect(hold.phase).toBe('pressing');
      expect(pipeline.takes.at(-1)!.input.onAudio).toBeUndefined();
      await elapse(400);
      await flush();
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      expect(native.impact).toHaveBeenCalledWith('medium');
      up(el, 100);
      act(() => hold.dismiss());

      // 3) startLocked on voiceHold 4: success vibration at start, no `onAudio`.
      pipeline.startMs = 0;
      native.notify.mockClear();
      await act(async () => { await hold.startLocked(); });
      await elapse(0);
      await flush();
      expect(hold.phase).toBe('locked');
      expect(hold.micStarting).toBe(false);
      expect(hold.awaitingLive).toBe(false);
      expect(pipeline.takes.at(-1)!.input.onAudio).toBeUndefined();
      expect(native.notify).toHaveBeenCalledWith('success');
      act(() => hold.cancelLocked());
      act(() => hold.dismiss());

      // 4) NATIVE_HOLD_GONE fallback: vibrates `medium` when replacement start() resolves (exact rc16).
      native.impact.mockClear();
      pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });
      down(el);
      await elapse(200);
      await say({ phase: 'recognised', take: 'n-gone', surface: surfaceId() });
      pipeline.startError = null;
      await elapse(0);
      await flush();
      await elapse(0);
      await flush();
      expect(hold.phase).toBe('listening');
      expect(hold.micStarting).toBe(false);
      expect(pipeline.takes.at(-1)!.input.onAudio).toBeUndefined();
      expect(native.impact).toHaveBeenCalledWith('medium');
      up(el);
    });

    it('shows rc16 interrupted/dropped card on pre-audio App end while keeping mic-interrupted telemetry across voiceHold 4, voiceHold 3, and Desktop', async () => {
      // 1) voiceHold 4 & voiceHold 3
      for (const live4 of [true, false]) {
        cleanup();
        await elapse(20);
        pipeline.takes = [];
        telemetry.emit.mockClear();
        native.holdLive.mockReturnValue(live4);
        const el = await mountFollowed();
        down(el);
        await elapse(200);
        await say({ phase: 'recognised', take: 'n-end', surface: surfaceId() });
        await elapse(100);
        pipeline.takes[0].captureClass.mockReturnValue('no_frames');
        await act(async () => pipeline.takes[0].reject(nativeCaptureEndedError('interrupted')));
        await flush();

        expect(hold.phase, `live4=${live4}`).toBe('interrupted');
        expect(hold.interruptReason, `live4=${live4}`).toBe('dropped');
        expect(hold.outcome, `live4=${live4}`).toBeNull();
        expect(holdLogs()).toEqual([
          expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-1' }),
        ]);
      }

      // 2) Desktop native capture ended by App before audio -> rc16 dropped card + mic-interrupted telemetry.
      cleanup();
      await elapse(20);
      pipeline.takes = [];
      telemetry.emit.mockClear();
      const win = window as unknown as Record<string, unknown>;
      Object.assign(win, { __AVIBE_DESKTOP_SHELL__: true, __AVIBE_DESKTOP_VOICE__: 1 });
      try {
        native.capture.mockReturnValue(true);
        native.hold.mockReturnValue(false);
        const el = await mount({ gesture: MOUSE_HOLD_GESTURE });
        down(el, 500, 'mouse');
        await elapse(350);
        await flush();
        await elapse(0);
        await flush();
        pipeline.takes[0].captureClass.mockReturnValue('no_frames');
        await act(async () => pipeline.takes[0].reject(nativeCaptureEndedError('route')));
        await flush();

        expect(hold.phase).toBe('interrupted');
        expect(hold.interruptReason).toBe('dropped');
        expect(hold.outcome).toBeNull();
        expect(holdLogs()).toEqual([
          expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted', dictationId: 'take-1' }),
        ]);
      } finally {
        delete win.__AVIBE_DESKTOP_SHELL__;
        delete win.__AVIBE_DESKTOP_VOICE__;
      }

      // 3) App ends a take AFTER audio arrived (without and with words on the card):
      //    with VOICE_HOLD_STARTING_CARD off, card shows rc16's `dropped` (both branches bite).
      for (const wordsOnCard of ['', '说到一半']) {
        for (const captureClass of ['sound', 'no_frames'] as const) {
          if (!wordsOnCard && captureClass === 'no_frames') continue;
          cleanup();
          await elapse(20);
          pipeline.takes = [];
          telemetry.emit.mockClear();
          native.holdLive.mockReturnValue(true);
          const el = await mountFollowed();
          down(el);
          await elapse(200);
          await say({ phase: 'recognised', take: 'n-after-audio', surface: surfaceId() });
          await elapse(100);
          if (wordsOnCard) await speak(wordsOnCard);
          pipeline.takes[0].captureClass.mockReturnValue(captureClass);
          pipeline.takes[0].voiced.mockReturnValue(captureClass === 'sound');
          await act(async () => pipeline.takes[0].reject(nativeCaptureEndedError('background')));
          await flush();

          expect(hold.phase, `${captureClass}/${wordsOnCard}`).toBe('interrupted');
          expect(hold.interruptReason, `${captureClass}/${wordsOnCard}`).toBe('dropped');
          expect(hold.text, `${captureClass}/${wordsOnCard}`).toBe(wordsOnCard);
          expect(holdLogs()).toEqual([
            expect.objectContaining({
              outcome: 'interrupted',
              interruptReason: captureClass === 'no_frames' ? 'mic-interrupted' : 'dropped',
              dictationId: 'take-1',
            }),
          ]);
        }
      }
    });

    it('keeps Ruling 7 active with the off-switch: failed prior recordings are detached on non-cancel endings and deleted on own Cancel or App Lock', async () => {
      const setupFailedPrior = async (live4: boolean, startMs = 0) => {
        cleanup();
        await elapse(20);
        pipeline.takes = [];
        pipeline.startMs = 0;
        native.holdLive.mockReturnValue(live4);
        const el = await mountFollowed({ onSystemInterrupt: 'interrupt' });
        down(el);
        await elapse(200);
        await say({ phase: 'recognised', take: 'n1', surface: surfaceId() });
        const l = hold.geo!.t.lock;
        move(el, hold.geo!.rootBottom - l.b, hold.geo!.rootLeft + l.x);
        up(el, hold.geo!.rootBottom - l.b, hold.geo!.rootLeft + l.x);
        await elapse(4_000);
        act(() => hold.cancelLocked());
        await elapse(300);
        pipeline.startMs = startMs;
        act(() => hold.undoCancel());
        await elapse(50);
        await flush();
        await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('connection')));
        await flush();
        pipeline.takes[1].canRetry.mockReturnValue(false);
        pipeline.takes[1].captureClass.mockReturnValue('no_frames');
        return pipeline.takes[1];
      };

      for (const live4 of [true, false]) {
        const tag = live4 ? 'v4' : 'v3';
        // Send before start answered -> detached, not aborted.
        await setupFailedPrior(live4, 2_000);
        act(() => hold.sendLocked());
        await flush();
        expect(pipeline.takes[0].detach, `${tag} before-start`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} before-start`).not.toHaveBeenCalled();

        // Mic busy -> detached, not aborted.
        let resumed = await setupFailedPrior(live4, 2_000);
        await act(async () => resumed.reject(Object.assign(new Error('busy'), { name: 'NotReadableError' })));
        await flush();
        expect(pipeline.takes[0].detach, `${tag} mic-busy`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} mic-busy`).not.toHaveBeenCalled();

        // Started resumed take ended by App before audio -> rc16 dropped card, mic-interrupted telemetry, AND failed prior detached.
        telemetry.emit.mockClear();
        resumed = await setupFailedPrior(live4, 0);
        await act(async () => resumed.reject(nativeCaptureEndedError('interrupted')));
        await flush();
        expect(hold.phase, `${tag} app-end`).toBe('interrupted');
        expect(hold.interruptReason, `${tag} app-end`).toBe('dropped');
        expect(pipeline.takes[0].detach, `${tag} app-end`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} app-end`).not.toHaveBeenCalled();
        expect(holdLogs()).toContainEqual(
          expect.objectContaining({ outcome: 'interrupted', interruptReason: 'mic-interrupted' }),
        );

        // Silent Send -> detached, not aborted.
        resumed = await setupFailedPrior(live4, 0);
        resumed.captureClass.mockReturnValue('silence');
        act(() => hold.sendLocked());
        await act(async () => resumed.reject(new VoiceTranscriptionError('empty')));
        await flush();
        expect(pipeline.takes[0].detach, `${tag} silent`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].abort, `${tag} silent`).not.toHaveBeenCalled();

        // Own Cancel (+5 s) still deletes (aborts) the failed prior.
        await setupFailedPrior(live4, 0);
        act(() => hold.cancelLocked());
        await elapse(5_100);
        expect(pipeline.takes[0].abort, `${tag} own-cancel`).toHaveBeenCalledTimes(1);
        expect(pipeline.takes[0].detach, `${tag} own-cancel`).not.toHaveBeenCalled();
      }

      // App Lock still deletes (aborts) the failed prior.
      await setupFailedPrior(true, 0);
      act(() => {
        Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: 30, locked: true } });
        window.dispatchEvent(new Event('avibe:voice-lock'));
      });
      await flush();
      expect(pipeline.takes[0].abort).toHaveBeenCalledTimes(1);
      expect(pipeline.takes[0].detach).not.toHaveBeenCalled();
      act(() => {
        Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: 31, locked: false } });
        window.dispatchEvent(new Event('avibe:voice-lock'));
      });
      pipeline.startMs = 0;
    });
  });
});

describe('App Lock cancels held voice rather than preserving an interruption', () => {
  let revision = 100;
  const signal = (locked: boolean) => act(() => {
    Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: ++revision, locked } });
    window.dispatchEvent(new Event('avibe:voice-lock'));
  });
  it('retains late successful retry words on the same interruption until explicit send', async () => {
    const el = await mount();
    try {
      signal(false); await holdFor(el); await elapse(1_000); up(el);
      await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('unavailable'))); await flush();
      let resolve!: (text: string) => void;
      pipeline.takes[0].retry.mockReturnValueOnce(new Promise((ok) => { resolve = ok; }));
      await act(async () => hold.retry());
      const original = hold.text;
      signal(true);
      await act(async () => resolve('retained recovered words'));
      expect(hold.phase).toBe('interrupted'); expect(hold.text).toBe(original);
      expect(send).not.toHaveBeenCalled(); expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
      signal(false);
      expect(hold.text).toBe('retained recovered words'); expect(hold.canRetry).toBe(false);
      await act(async () => hold.sendInterrupted());
      expect(send).toHaveBeenCalledExactlyOnceWith('retained recovered words', { input: 'voice' });
      expect(pipeline.takes[0].retry).toHaveBeenCalledOnce();
    } finally { Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__'); }
  });
  it.each(['pressing', 'starting', 'listening', 'settling'] as const)('invalidates %s, late pointer release and final words', async (phase) => {
    const el = await mount();
    try {
      signal(false);
      if (phase === 'starting') pipeline.startMs = 5000;
      down(el);
      if (phase !== 'pressing') await act(async () => { await vi.advanceTimersByTimeAsync(phase === 'starting' ? 250 : 1000); });
      const old = pipeline.takes[0];
      if (phase === 'settling') up(el);
      signal(true);
      expect(hold.phase).toBe('idle');
      if (old) { expect(old.abort).toHaveBeenCalled(); expect(old.setAside).not.toHaveBeenCalled(); }
      up(el); down(el);
      signal(false);
      await act(async () => { old?.resolve('stale words'); await vi.advanceTimersByTimeAsync(6000); });
      expect(send).not.toHaveBeenCalled(); expect(onTap).not.toHaveBeenCalled();
      expect(hold.phase).toBe('idle');
      pipeline.startMs = 0;
      down(el); await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      up(el); await act(async () => pipeline.takes.at(-1)!.resolve('fresh words'));
      expect(send).toHaveBeenCalledWith('fresh words', expect.anything());
    } finally { Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__'); }
  });
});

describe('slide-to-Edit and slide-to-Lock arc', () => {
  const PHONE_BOX = new DOMRect(16, 768, 358, 60);
  const pointOf = (target: 'cancel' | 'lock' | 'edit') => {
    const g = hold.geo!;
    const pt = g.t[target];
    return { x: g.rootLeft + pt.x, y: g.rootBottom - pt.b };
  };
  const mountArc = async (options: Partial<HoldToTalkOptions> = {}) => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 844 });
    return mount({
      arcAnchor: () => PHONE_BOX,
      bounds: () => PHONE_BOX,
      ...options,
    });
  };

  const startArcHold = async (el: HTMLElement, pointerType: 'touch' | 'mouse' = 'touch') => {
    down(el, 798, pointerType);
    await elapse(pointerType === 'mouse' ? 350 : 200);
    await flush();
    await elapse(0);
    await flush();
  };

  beforeAll(async () => {
  await loadVoiceRuntime();
});

beforeEach(() => {
    native.keepAwake.mockClear();
  });

  it('tracks holding over Cancel, Lock, and Edit with hysteresis, and a release on Cancel sends nothing', async () => {
    const el = await mountArc();
    await startArcHold(el, 'touch');
    await speak('测试一下');
    expect(hold.phase).toBe('recording');
    expect(hold.over).toBe('home');

    // Slide onto Lock (up-left): phase stays recording (not armed), over is lock.
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    expect(hold.over).toBe('lock');
    expect(hold.phase).toBe('recording');

    // Hysteresis: moving 50 px away from Lock (< 58 px leave radius) keeps Lock active; 62 px leaves it.
    move(el, lock.y + 50, lock.x);
    expect(hold.over).toBe('lock');
    move(el, lock.y + 62, lock.x);
    expect(hold.over).toBe('home');

    // Slide onto Edit (up-right): phase stays recording, over is edit.
    const edit = pointOf('edit');
    move(el, edit.y, edit.x);
    expect(hold.over).toBe('edit');
    expect(hold.phase).toBe('recording');

    // Slide onto Cancel (straight up): arms cancel; words already on the card can be taken back.
    const cancel = pointOf('cancel');
    move(el, cancel.y, cancel.x);
    expect(hold.over).toBe('cancel');
    expect(hold.phase).toBe('armed');
    fireEvent.pointerUp(el, { pointerId: 1, clientX: cancel.x, clientY: cancel.y });
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('cancelled');
    expect(hold.canUndoCancel).toBe(true);
    expect(send).not.toHaveBeenCalled();
  });

  /** Holds, says `words`, and lets go on Cancel after `ms`. */
  const slideToCancel = async (el: HTMLElement, words: string, ms = 3_000) => {
    await startArcHold(el, 'touch');
    if (words) await speak(words);
    await elapse(ms);
    const cancel = pointOf('cancel');
    move(el, cancel.y, cancel.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: cancel.x, clientY: cancel.y });
  };

  it('takes a slid cancel back into the composer box: nothing is sent, no microphone opens', async () => {
    const onEdit = vi.fn();
    const onEditStart = vi.fn();
    const el = await mountArc({ onEdit, onEditStart });
    await slideToCancel(el, '先说一半');
    const [take] = pipeline.takes;
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('cancelled');
    expect(hold.canUndoCancel).toBe(true);
    expect(take.shelve).toHaveBeenCalledTimes(1);
    expect(take.abort).not.toHaveBeenCalled();
    expect(take.unshelve).not.toHaveBeenCalled();

    await elapse(4_000);
    act(() => hold.undoCancel());
    expect(take.unshelve).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('settling');
    expect(hold.settleFor).toBe('edit');
    expect(hold.canUndoCancel).toBe(false);
    expect(onEditStart).toHaveBeenCalledTimes(1);
    await act(async () => take.resolve('先说一半，再说一半。'));
    await flush();
    expect(onEdit).toHaveBeenCalledExactlyOnceWith('先说一半，再说一半。');
    expect(hold.phase).toBe('idle');
    expect(send).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(1);
  });

  it('takes a slid cancel back into the edit card on the avatar, to be sent by a tap', async () => {
    const el = await mountArc();
    await slideToCancel(el, '说完了');
    act(() => hold.undoCancel());
    await act(async () => pipeline.takes[0].resolve('taken back'));
    await flush();
    expect(hold.phase).toBe('editing');
    expect(hold.editText).toBe('taken back');
    expect(send).not.toHaveBeenCalled();
    act(() => hold.sendEdited());
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('taken back', { input: 'voice' });
  });

  it('lands the words already heard when a take brought back cannot be transcribed', async () => {
    const onEdit = vi.fn();
    const el = await mountArc({ onEdit });
    await slideToCancel(el, '听到的话');
    act(() => hold.undoCancel());
    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('unavailable')));
    await flush();
    expect(onEdit).toHaveBeenCalledExactlyOnceWith('听到的话');
  });

  it('offers nothing after silence, throws the take away after 5 s, and at a new press', async () => {
    const el = await mountArc();
    await slideToCancel(el, '');
    expect(hold.outcome).toBe('cancelled');
    expect(hold.canUndoCancel).toBe(false);
    expect(pipeline.takes[0].shelve).not.toHaveBeenCalled();
    expect(pipeline.takes[0].abort).toHaveBeenCalled();

    await slideToCancel(el, '第一句');
    await elapse(5_000);
    expect(hold.canUndoCancel).toBe(false);
    expect(pipeline.takes[1].abort).toHaveBeenCalledTimes(1);
    act(() => hold.undoCancel());
    expect(pipeline.takes[1].unshelve).not.toHaveBeenCalled();

    await slideToCancel(el, '第二句');
    await startArcHold(el, 'touch');
    expect(pipeline.takes[2].abort).toHaveBeenCalledTimes(1);
    expect(hold.canUndoCancel).toBe(false);
    expect(pipeline.takes).toHaveLength(4);
    await speak('第三句');
    expect(hold.text).toBe('第三句');
  });

  it('offers a take with sound but no live words only after a second', async () => {
    const el = await mountArc();
    await startArcHold(el, 'touch');
    pipeline.takes[0].isSilent.mockReturnValue(false);
    const cancel = pointOf('cancel');
    await elapse(500);
    move(el, cancel.y, cancel.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: cancel.x, clientY: cancel.y });
    expect(hold.canUndoCancel).toBe(false);

    await startArcHold(el, 'touch');
    pipeline.takes[1].isSilent.mockReturnValue(false);
    await elapse(1_100);
    move(el, cancel.y, cancel.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: cancel.x, clientY: cancel.y });
    expect(hold.canUndoCancel).toBe(true);
  });

  it('leaves nothing to take back when the app was locked meanwhile', async () => {
    const onEdit = vi.fn();
    const el = await mountArc({ onEdit });
    await slideToCancel(el, '说过的');
    pipeline.takes[0].unshelve.mockReturnValue(false);
    act(() => hold.undoCancel());
    await flush();
    expect(hold.phase).toBe('idle');
    expect(onEdit).not.toHaveBeenCalled();
  });

  it('locks on release over Lock, keeps screen awake, and sends on tap Send', async () => {
    const releaseWakeLock = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'wakeLock', {
      configurable: true,
      value: { request: vi.fn(async () => ({ release: releaseWakeLock })) },
    });
    try {
      const el = await mountArc();
      await startArcHold(el, 'touch');
      await speak('继续说话');
      const lock = pointOf('lock');
      move(el, lock.y, lock.x);
      fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });

      expect(hold.phase).toBe('locked');
      expect(hold.over).toBe('home');
      expect(native.keepAwake).toHaveBeenCalledWith(true);
      await flush();

      // Still recording hands-free; tap Send finishes and sends.
      await elapse(1_000);
      act(() => hold.sendLocked());
      expect(hold.phase).toBe('settling');
      expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
      await act(async () => pipeline.takes[0].resolve('继续说话，整理好了'));
      await flush();

      expect(send).toHaveBeenCalledWith('继续说话，整理好了', { input: 'voice' });
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('sent');
      expect(native.keepAwake).toHaveBeenCalledWith(false);
      expect(releaseWakeLock).toHaveBeenCalled();
    } finally {
      Reflect.deleteProperty(navigator, 'wakeLock');
    }
  });

  it('cancels a locked take at once with 5 s Undo that brings it back locked, and drops it after 5 s', async () => {
    const el = await mountArc();
    await startArcHold(el, 'touch');
    await speak('第一句');
    await elapse(4_000);
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');
    expect(hold.seconds).toBe(4);

    // Tap Cancel while locked: stops mic immediately, shows undoable cancelled state.
    act(() => hold.cancelLocked());
    expect(pipeline.takes[0].abort).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('cancelled');
    expect(hold.canUndoCancel).toBe(true);

    // Undo within 5 s: restores locked phase with prior words and clock, resumes recording.
    await elapse(2_000);
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('locked');
    expect(hold.canUndoCancel).toBe(false);
    expect(hold.text).toBe('第一句');
    expect(hold.seconds).toBe(4);
    expect(pipeline.takes).toHaveLength(2);

    // Speaking more appends to the prior words and sends combined text.
    await act(async () => pipeline.takes[1].input.onPreviewParts?.({ text: '第二句', stash: '' }));
    expect(hold.text).toBe('第一句第二句');
    act(() => hold.sendLocked());
    await act(async () => pipeline.takes[1].resolve('第二句。'));
    await flush();
    expect(send).toHaveBeenCalledWith('第一句第二句。', { input: 'voice' });

    // Cancel again and let the 5 s window expire: undo is gone and outcome clears.
    await startArcHold(el, 'touch');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    expect(hold.canUndoCancel).toBe(true);
    await elapse(5_000);
    expect(hold.canUndoCancel).toBe(false);
    expect(hold.outcome).toBeNull();
  });

  it('edits from the composer: fires onEditStart on release, tidies via the same pass, lands in draft without sending, and falls back to raw on tidy failure', async () => {
    const onEditStart = vi.fn();
    const onEdit = vi.fn();
    const el = await mountArc({ onEditStart, onEdit });
    await startArcHold(el, 'touch');
    await speak('嗯那个明天三点开会');
    await elapse(600);

    const edit = pointOf('edit');
    move(el, edit.y, edit.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: edit.x, clientY: edit.y });

    // Focus callback fired synchronously inside pointerup; settling for edit.
    expect(onEditStart).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('settling');
    expect(hold.settleFor).toBe('edit');
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);

    await act(async () => pipeline.takes[0].resolve('明天三点开会。'));
    await flush();
    expect(onEdit).toHaveBeenCalledWith('明天三点开会。');
    expect(send).not.toHaveBeenCalled();
    expect(hold.phase).toBe('idle');

    // Tidy failure falls back to the raw words already heard.
    onEdit.mockClear();
    await startArcHold(el, 'touch');
    await speak('原始转写内容');
    await elapse(600);
    move(el, edit.y, edit.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: edit.x, clientY: edit.y });
    await act(async () => pipeline.takes[1].reject(new VoiceTranscriptionError('unavailable')));
    await flush();
    expect(onEdit).toHaveBeenCalledWith('原始转写内容');
    expect(hold.phase).toBe('idle');
  });

  it('edits from the avatar in place: settles into editing phase with tidied editText and sends with voice metadata', async () => {
    const onEditStart = vi.fn();
    const el = await mountArc({ inlineEdit: true, onEditStart });
    await startArcHold(el, 'touch');
    await speak('帮我查一下航班');
    await elapse(600);

    const edit = pointOf('edit');
    move(el, edit.y, edit.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: edit.x, clientY: edit.y });
    expect(onEditStart).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('settling');
    expect(hold.settleFor).toBe('edit');

    await act(async () => pipeline.takes[0].resolve('帮我查一下明早的航班。'));
    await flush();
    expect(hold.phase).toBe('editing');
    expect(hold.editText).toBe('帮我查一下明早的航班。');

    act(() => hold.setEditText('帮我查一下明早 9:40 的航班。'));
    await act(async () => hold.sendEdited());
    await flush();
    expect(send).toHaveBeenCalledWith('帮我查一下明早 9:40 的航班。', { input: 'voice' });
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('sent');
  });

  it('keeps words on locked interruption (backgrounding / touch blur), while desktop locked survives window blur', async () => {
    // Touch locked: window blur (screen lock / Control Center) interrupts keeping words.
    const el = await mountArc({ inlineEdit: true });
    await startArcHold(el, 'touch');
    await speak('被打断前说的话');
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    act(() => window.dispatchEvent(new Event('blur')));
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
    await act(async () => pipeline.takes[0].resolve('被打断前说的话'));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('system');
    expect(hold.text).toBe('被打断前说的话');

    // Cancel while interrupted is also undoable for 5 s.
    act(() => hold.cancelLocked());
    expect(hold.phase).toBe('idle');
    expect(hold.canUndoCancel).toBe(true);
    act(() => hold.undoCancel());
    expect(hold.phase).toBe('interrupted');
    expect(hold.text).toBe('被打断前说的话');
    act(() => hold.discard());
    cleanup();

    // Desktop mouse locked: window blur does NOT interrupt (user can switch windows while dictating).
    const desktopEl = await mountArc({
      gesture: (p) => (p === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
      inlineEdit: true,
    });
    await startArcHold(desktopEl, 'mouse');
    await speak('桌面切换窗口继续录');
    const deskLock = pointOf('lock');
    move(desktopEl, deskLock.y, deskLock.x);
    fireEvent.pointerUp(desktopEl, { pointerId: 1, clientX: deskLock.x, clientY: deskLock.y });
    expect(hold.phase).toBe('locked');

    act(() => window.dispatchEvent(new Event('blur')));
    expect(hold.phase).toBe('locked');

    // Moving mouse outside both box and arc while holding sets over='away' and arms cancel.
    act(() => hold.discard());
    await startArcHold(desktopEl, 'mouse');
    move(desktopEl, 10, 10);
    expect(hold.over).toBe('away');
    expect(hold.phase).toBe('armed');
    fireEvent.pointerUp(desktopEl, { pointerId: 1, clientX: 10, clientY: 10 });
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('cancelled');
  });

  it('caps a locked take at 5 minutes (300 s), keeping the words in interrupted state', async () => {
    const el = await mountArc();
    await startArcHold(el, 'touch');
    await speak('说了很长一段话');
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    // Advance 299 s: still locked (in the last-30s warning window).
    await elapse(299_000);
    expect(hold.phase).toBe('locked');
    expect(hold.seconds).toBe(299);

    // Reaching 300 s ends the take automatically, keeping the words.
    await elapse(1_000);
    expect(pipeline.takes[0].finish).toHaveBeenCalledTimes(1);
    await act(async () => pipeline.takes[0].resolve('说了很长一段话。'));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('cap');
    expect(hold.text).toBe('说了很长一段话。');
  });

  it('starts directly in locked mode via startLocked (VoiceOver accessibility action)', async () => {
    await mountArc();
    await act(async () => { await hold.startLocked(); });
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('locked');
    expect(pipeline.takes).toHaveLength(1);
    expect(native.keepAwake).toHaveBeenCalledWith(true);
  });

  it('recovers pending prior words when an undo-resumed non-live take finishes silently', async () => {
    const el = await mountArc({ inlineEdit: true });
    await startArcHold(el, 'touch');
    // Simulate live recognition unavailable so no interim text is present before cancel.
    await act(async () => { pipeline.takes[0].input.onLiveChange?.(false); });
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    act(() => hold.cancelLocked());
    expect(hold.canUndoCancel).toBe(true);
    // Undo resumes a fresh take while take[0] is still transcribing in the background.
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('locked');
    expect(pipeline.takes).toHaveLength(2);

    // User says nothing new and taps Send; take[1] rejects with empty, take[0] finishes with words.
    act(() => hold.sendLocked());
    await act(async () => {
      pipeline.takes[1].reject(new VoiceTranscriptionError('empty', 'nothing heard'));
      pipeline.takes[0].resolve('刚才那段没有丢');
    });
    await flush();
    expect(send).toHaveBeenCalledWith('刚才那段没有丢', { input: 'voice' });
    expect(hold.outcome).toBe('sent');
  });

  it('keeps kept recordings on empty interrupted sendLocked, keeps edit-send in edit card, and ignores IME Esc', async () => {
    let resolveSend!: (ok: boolean) => void;
    send.mockImplementation(() => new Promise<boolean>((r) => { resolveSend = r; }));

    const el = await mountArc({ inlineEdit: true });
    await startArcHold(el, 'touch');
    // Drop with no words -> interrupted empty.
    await act(async () => { pipeline.takes[0].reject(new VoiceTranscriptionError('failed', 'offline')); });
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.text).toBe('');
    // Tapping sendLocked while empty must NOT abort the kept recording.
    act(() => hold.sendLocked());
    expect(pipeline.takes[0].abort).not.toHaveBeenCalled();
    expect(hold.phase).toBe('interrupted');

    // Esc on interrupted routes through cancelLocked (5s undo) instead of immediate permanent abort.
    act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(hold.phase).toBe('idle');
    expect(hold.canUndoCancel).toBe(true);
    act(() => hold.undoCancel());
    expect(hold.phase).toBe('interrupted');
    act(() => hold.discard());

    // Edit-send stays in edit-send settling state until send completes, and ignores IME composing Esc.
    await startArcHold(el, 'touch');
    await speak('需要修改的句子');
    const edit = pointOf('edit');
    move(el, edit.y, edit.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: edit.x, clientY: edit.y });
    await act(async () => pipeline.takes[1].resolve('需要修改的句子'));
    await flush();
    expect(hold.phase).toBe('editing');

    // IME composing Esc must NOT cancel editing.
    const imeEsc = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true });
    Object.defineProperty(imeEsc, 'isComposing', { value: true });
    act(() => { window.dispatchEvent(imeEsc); });
    expect(hold.phase).toBe('editing');

    act(() => hold.setEditText('改好了的句子'));
    act(() => hold.sendEdited());
    expect(hold.phase).toBe('settling');
    expect(hold.settleFor).toBe('edit-send');
    expect(hold.editText).toBe('改好了的句子');

    await act(async () => { resolveSend(true); });
    await flush();
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('sent');
  });

  it('preserves earlier non-live prior promises across repeated Cancel/Undo and combines prior words on retry', async () => {
    const el = await mountArc({ inlineEdit: true });
    await startArcHold(el, 'touch');
    await act(async () => { pipeline.takes[0].input.onLiveChange?.(false); });
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    // First Cancel → Undo (non-live take[0] finalizing in background).
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(2);
    await act(async () => { pipeline.takes[1].input.onLiveChange?.(false); });

    // Second Cancel → Undo (composes take[0] + take[1] promises).
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(3);

    // Send on take[2]: all three segments combine in order and both prior takes are marked landed.
    act(() => hold.sendLocked());
    await act(async () => {
      pipeline.takes[0].resolve('第一段');
      pipeline.takes[1].resolve('第二段');
      pipeline.takes[2].resolve('第三段');
    });
    await flush();
    expect(send).toHaveBeenCalledWith('第一段第二段第三段', { input: 'voice' });
    expect(pipeline.takes[0].landed).toHaveBeenCalledTimes(1);
    expect(pipeline.takes[1].landed).toHaveBeenCalledTimes(1);
    expect(pipeline.takes[2].landed).toHaveBeenCalledTimes(1);

    // Retry after an undo-resumed take fails combines prior words with the retried words.
    send.mockClear();
    await startArcHold(el, 'touch');
    await speak('前半句');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    const resumed = pipeline.takes[pipeline.takes.length - 1];
    resumed.retry.mockResolvedValue('后半句');
    await act(async () => { resumed.reject(new VoiceTranscriptionError('failed', 'offline')); });
    await flush();
    expect(hold.phase).toBe('interrupted');

    await act(async () => { hold.retry(); });
    await flush();
    expect(send).toHaveBeenCalledWith('前半句后半句', { input: 'voice' });
  });

  it('preserves restored words if Send arrives before replacement mic startup, and sets aside retained prior takes on cancelSettling', async () => {
    const el = await mountArc({ inlineEdit: true });
    await startArcHold(el, 'touch');
    await speak('撤销前已经说完');
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());

    // Delay replacement mic startup so Send arrives while !current.started.
    pipeline.startMs = 200;
    act(() => hold.undoCancel());
    expect(hold.phase).toBe('locked');
    act(() => hold.sendLocked());
    await flush();
    expect(send).toHaveBeenCalledWith('撤销前已经说完', { input: 'voice' });
    expect(hold.outcome).toBe('sent');
    await elapse(250);
    await flush();
    pipeline.startMs = 0;

    // Non-live Cancel → Undo → Send → cancelSettling releases both replacement and retained prior take.
    send.mockClear();
    pipeline.keepOnSetAside = true;
    await startArcHold(el, 'touch');
    const priorTake = pipeline.takes[pipeline.takes.length - 1];
    await act(async () => { priorTake.input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    const replacement = pipeline.takes[pipeline.takes.length - 1];
    act(() => hold.sendLocked());
    expect(hold.phase).toBe('settling');

    await act(async () => { hold.cancelSettling?.(); });
    await flush();
    expect(replacement.setAside).toHaveBeenCalledTimes(1);
    expect(priorTake.setAside).toHaveBeenCalledTimes(1);
    expect(hold.outcome).toBe('kept');
  });

  it('combines mixed non-live/live Cancel/Undo segments, detaches prior takes on unmount, and preserves Edit intent on retry', async () => {
    const onEdit = vi.fn();
    const el = await mountArc({ onEdit });

    // Non-live take[0] -> Cancel -> Undo -> live take[1] -> Cancel -> Undo -> take[2] -> Send.
    await startArcHold(el, 'touch');
    const lock = pointOf('lock');
    await act(async () => { pipeline.takes[0].input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    await speak('第二段');
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    act(() => hold.sendLocked());
    await act(async () => {
      pipeline.takes[0].resolve('第一段');
      pipeline.takes[2].resolve('第三段');
    });
    await flush();
    expect(send).toHaveBeenCalledWith('第一段第二段第三段', { input: 'voice' });

    // Edit on a non-live take fails transcription -> Retry lands in onEdit instead of sending.
    send.mockClear();
    await startArcHold(el, 'touch');
    await elapse(600);
    const editTake = pipeline.takes[pipeline.takes.length - 1];
    const edit = pointOf('edit');
    move(el, edit.y, edit.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: edit.x, clientY: edit.y });
    editTake.retry.mockResolvedValue('重试后的编辑文字');
    await act(async () => { editTake.reject(new VoiceTranscriptionError('failed', 'offline')); });
    await flush();
    expect(hold.phase).toBe('interrupted');
    await act(async () => { hold.retry(); });
    await flush();
    expect(onEdit).toHaveBeenCalledWith('重试后的编辑文字');
    expect(send).not.toHaveBeenCalled();

    // Unmounting while a non-live Cancel -> Undo take is live detaches both replacement and priorTake.
    await startArcHold(el, 'touch');
    const priorForUnmount = pipeline.takes[pipeline.takes.length - 1];
    await act(async () => { priorForUnmount.input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    const replacementForUnmount = pipeline.takes[pipeline.takes.length - 1];
    cleanup();
    expect(priorForUnmount.detach).toHaveBeenCalledTimes(1);
    expect(replacementForUnmount.detach).toHaveBeenCalledTimes(1);
  });

  it('detaches a failed non-live prior segment on send and aborts interrupted nested priorTakes when undo expires', async () => {
    const el = await mountArc({ inlineEdit: true });
    await startArcHold(el, 'touch');
    const lock = pointOf('lock');
    const failedPrior = pipeline.takes[0];
    await act(async () => { failedPrior.input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    const secondTake = pipeline.takes[1];
    act(() => hold.sendLocked());
    await act(async () => {
      failedPrior.reject(new VoiceTranscriptionError('failed', 'offline'));
      secondTake.resolve('后半段成功了');
    });
    await flush();
    expect(send).toHaveBeenCalledWith('后半段成功了', { input: 'voice' });
    // Failed prior segment is detached for pending-voice recovery instead of deleted by landed().
    expect(failedPrior.detach).toHaveBeenCalledTimes(1);
    expect(failedPrior.landed).not.toHaveBeenCalled();

    // Non-live Cancel -> Undo -> interrupted -> Cancel -> undo expires aborts nested priorTake too.
    await startArcHold(el, 'touch');
    const nestedPrior = pipeline.takes[pipeline.takes.length - 1];
    await act(async () => { nestedPrior.input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    const interruptedResumed = pipeline.takes[pipeline.takes.length - 1];
    await act(async () => {
      nestedPrior.resolve('前段');
      interruptedResumed.reject(new VoiceTranscriptionError('failed', 'offline'));
    });
    await flush();
    expect(hold.phase).toBe('interrupted');

    act(() => hold.cancelLocked());
    await elapse(5_000);
    expect(nestedPrior.abort).toHaveBeenCalledTimes(1);
    expect(interruptedResumed.abort).toHaveBeenCalledTimes(1);
  });

  it('awaits pending non-live prior transcription before landing Send or Edit after interrupted Undo fallback', async () => {
    const onEdit = vi.fn();
    const el = await mountArc({ onEdit });

    // 1) Send path: non-live seg 1 -> Cancel -> Undo -> live seg 2 -> Cancel -> competing mic -> Undo -> immediate Send.
    await startArcHold(el, 'touch');
    const lock = pointOf('lock');
    const priorForSend = pipeline.takes[pipeline.takes.length - 1];
    await act(async () => { priorForSend.input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    await speak('第二段');
    act(() => hold.cancelLocked());

    pipeline.captureActive = true;
    try {
      act(() => hold.undoCancel());
      expect(hold.phase).toBe('interrupted');
      expect(hold.text).toBe('第二段');

      // Tap Send before segment 1's background HTTP transcription finishes: must wait in settling.
      act(() => hold.sendLocked());
      expect(hold.phase).toBe('settling');
      expect(send).not.toHaveBeenCalled();
      expect(priorForSend.landed).not.toHaveBeenCalled();

      await act(async () => { priorForSend.resolve('第一段'); });
      await flush();
      expect(send).toHaveBeenCalledTimes(1);
      expect(send).toHaveBeenCalledWith('第一段第二段', { input: 'voice' });
      expect(priorForSend.landed).toHaveBeenCalledTimes(1);
      expect(hold.outcome).toBe('sent');
    } finally {
      pipeline.captureActive = false;
    }

    // 2) Edit path: same sequence, immediate Edit before segment 1 finishes; also survives another Cancel -> Undo.
    send.mockClear();
    onEdit.mockClear();
    await startArcHold(el, 'touch');
    const priorForEdit = pipeline.takes[pipeline.takes.length - 1];
    await act(async () => { priorForEdit.input.onLiveChange?.(false); });
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    await speak('后半句');
    act(() => hold.cancelLocked());

    pipeline.captureActive = true;
    try {
      act(() => hold.undoCancel());
      expect(hold.phase).toBe('interrupted');
      // Another Cancel -> Undo while interrupted keeps awaiting the pending prior promise.
      act(() => hold.cancelLocked());
      act(() => hold.undoCancel());
      expect(hold.phase).toBe('interrupted');

      act(() => hold.editLocked());
      expect(hold.phase).toBe('settling');
      expect(hold.settleFor).toBe('edit');
      expect(onEdit).not.toHaveBeenCalled();
      expect(priorForEdit.landed).not.toHaveBeenCalled();

      await act(async () => { priorForEdit.resolve('前半句'); });
      await flush();
      expect(onEdit).toHaveBeenCalledTimes(1);
      expect(onEdit).toHaveBeenCalledWith('前半句后半句');
      expect(send).not.toHaveBeenCalled();
      expect(priorForEdit.landed).toHaveBeenCalledTimes(1);
    } finally {
      pipeline.captureActive = false;
    }
  });

  it('anchors the composer arc to the press X on desktop (and follows it in hit-testing) while keeping phone centred', async () => {
    const DESKTOP_BOX = new DOMRect(304, 824, 1080, 60);
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1440 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
    const el = await mount({
      arcAnchor: () => DESKTOP_BOX,
      bounds: () => DESKTOP_BOX,
      arcFollowsPressX: true,
    });
    const leftThirdX = DESKTOP_BOX.left + DESKTOP_BOX.width / 3; // 664
    fireEvent.pointerDown(el, { pointerId: 1, button: 0, clientX: leftThirdX, clientY: 854, pointerType: 'mouse' });
    await elapse(350);
    await flush();
    await elapse(0);
    await flush();

    expect(hold.geo?.px).toBeCloseTo(leftThirdX, 4);
    expect(hold.geo?.t.cancel.x).toBeCloseTo(leftThirdX, 4);
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    expect(hold.over).toBe('lock');
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');
    // Geometry stays anchored at the press X after locking.
    expect(hold.geo?.px).toBeCloseTo(leftThirdX, 4);
    act(() => hold.cancelLocked());
    cleanup();

    // Phone width (< 768px) ignores press X and stays centred above the input box.
    const phoneEl = await mountArc({ arcFollowsPressX: true });
    fireEvent.pointerDown(phoneEl, { pointerId: 1, button: 0, clientX: PHONE_BOX.left + 40, clientY: 798, pointerType: 'touch' });
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    expect(hold.geo?.px).toBeCloseTo(PHONE_BOX.left + PHONE_BOX.width / 2, 4);
    fireEvent.pointerUp(phoneEl, { pointerId: 1, clientX: PHONE_BOX.left + 40, clientY: 798 });
  });

  it('keeps a release on Cancel at 450 ms as a cancel, not a tap', async () => {
    const el = await mountArc();
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    await elapse(250); // total 450 ms (< 500 ms)
    const cancel = pointOf('cancel');
    move(el, cancel.y, cancel.x);
    expect(hold.over).toBe('cancel');
    expect(hold.phase).toBe('armed');
    fireEvent.pointerUp(el, { pointerId: 1, clientX: cancel.x, clientY: cancel.y });
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('cancelled');
    expect(onTap).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });
});

describe('plain release within 500 ms converts to a tap', () => {
  const holdLogs = () => telemetry.emit.mock.calls
    .map(([event]) => event as { event: string; entry?: string; outcome?: string })
    .filter((event) => event.event === 'dictation_finalized' && event.entry === 'hold');

  it('mouse on a Bot avatar released at 400 ms switches once with no note and logs hold_tap', async () => {
    const switchBot = vi.fn();
    function BotAvatarButton() {
      const value = useHoldToTalk({
        send,
        onTap: switchBot,
        gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
      });
      useLayoutEffect(() => {
        probe.current = value;
      });
      return (
        <button
          type="button"
          {...value.bind}
          onClick={(event) => {
            value.bind.onClick(event);
            if (!event.defaultPrevented) switchBot();
          }}
        >
          PM
        </button>
      );
    }
    render(<BotAvatarButton />);
    await act(async () => undefined);
    const btn = screen.getByRole('button', { name: 'PM' });
    down(btn, 500, 'mouse');
    await elapse(350);
    await flush();
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');

    await elapse(50); // 400 ms from press
    up(btn);
    // Browser fires click right after pointerup; handled flag spends it so switch runs once only.
    fireEvent.click(btn, { detail: 1 });
    await flush();

    expect(switchBot).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBeNull();
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(holdLogs().map((event) => event.outcome)).toEqual(['hold_tap']);
  });

  it('finger released at 300 ms converts to a tap with no note and logs hold_tap', async () => {
    const el = await mount();
    down(el, 500, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');

    await elapse(100); // 300 ms from press
    up(el);
    await flush();

    expect(onTap).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBeNull();
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(holdLogs().map((event) => event.outcome)).toEqual(['hold_tap']);
  });

  it('composer mouse press released at 400 ms focuses the input with no note', async () => {
    function ComposerBox() {
      const ref = useRef<HTMLTextAreaElement | null>(null);
      const value = useHoldToTalk({
        send,
        onTap: () => ref.current?.focus(),
        gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
      });
      useLayoutEffect(() => {
        probe.current = value;
      });
      return (
        <div data-testid="box" {...value.bind}>
          <textarea ref={ref} aria-label="Message" />
        </div>
      );
    }
    render(<ComposerBox />);
    await act(async () => undefined);
    const box = screen.getByTestId('box');
    const textarea = screen.getByRole('textbox', { name: 'Message' });
    expect(document.activeElement).not.toBe(textarea);

    down(box, 500, 'mouse');
    await elapse(350);
    await flush();
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');

    await elapse(50); // 400 ms from press
    up(box);
    await flush();

    expect(document.activeElement).toBe(textarea);
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBeNull();
    expect(send).not.toHaveBeenCalled();
    expect(holdLogs().map((event) => event.outcome)).toEqual(['hold_tap']);
  });

  it('keeps today’s too-short outcome on a plain release at 600 ms with nothing heard', async () => {
    // Mouse (holdMs 350): 600 ms from press -> too-short, no tap.
    const mouseEl = await mount({ gesture: () => MOUSE_HOLD_GESTURE });
    down(mouseEl, 500, 'mouse');
    await elapse(350);
    await flush();
    await elapse(0);
    await flush();
    await elapse(250); // 600 ms from press
    up(mouseEl);
    await flush();
    expect(onTap).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('too-short');
    expect(holdLogs().at(-1)?.outcome).toBe('too_short');
    cleanup();

    // Finger (holdMs 200): 600 ms from press -> too-short, no tap.
    const touchEl = await mount();
    down(touchEl, 500, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    await elapse(400); // 600 ms from press
    up(touchEl);
    await flush();
    expect(onTap).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('too-short');
    expect(holdLogs().at(-1)?.outcome).toBe('too_short');
  });

  it('keeps today’s outcome when a take has a prefix or prior take', async () => {
    const BOX = new DOMRect(16, 768, 358, 60);
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 844 });
    const el = await mount({ arcAnchor: () => BOX, bounds: () => BOX });
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    await speak('保留的前缀');
    const lockPt = { x: hold.geo!.rootLeft + hold.geo!.t.lock.x, y: hold.geo!.rootBottom - hold.geo!.t.lock.b };
    move(el, lockPt.y, lockPt.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lockPt.x, clientY: lockPt.y });
    expect(hold.phase).toBe('locked');

    // Cancel and Undo -> resumed locked take carries prefixText; immediate Send (< 500 ms) delivers it.
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    await elapse(0);
    await flush();
    await elapse(100);
    act(() => hold.sendLocked());
    await act(async () => pipeline.takes[1].resolve(''));
    await flush();
    expect(onTap).not.toHaveBeenCalled();
    expect(send).toHaveBeenCalledWith('保留的前缀', { input: 'voice' });
    expect(hold.outcome).toBe('sent');
  });

  it('on Desktop shell, converts 400 ms release to tap only when mic was already authorized, keeping asking on first prompt', async () => {
    const key = 'avibe.voice.desktopMicOpened';
    window.localStorage.removeItem(key);
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    try {
      const mountFreshDesktop = async () => {
        vi.resetModules();
        const {
          MOUSE_HOLD_GESTURE: freshMouseGesture,
          useHoldToTalk: useFreshHoldToTalk,
        } = await import('./useHoldToTalk');
        function FreshDesktopHarness() {
          const value = useFreshHoldToTalk({
            send,
            onTap,
            gesture: (pointerType) => (pointerType === 'mouse' ? freshMouseGesture : {}),
          });
          useLayoutEffect(() => {
            probe.current = value;
          });
          return <button type="button" data-testid="held" {...value.bind} />;
        }
        render(<FreshDesktopHarness />);
        await act(async () => undefined);
        return screen.getByTestId('held');
      };

      // First press without Desktop authorization marker: mic still starting at 400 ms -> asking (permission prompt).
      pipeline.startMs = 200;
      const el = await mountFreshDesktop();
      down(el, 500, 'mouse');
      await elapse(350);
      await flush();
      await elapse(50); // 400 ms, !current.started, !granted, !micOpenedBefore
      up(el);
      await flush();
      expect(onTap).not.toHaveBeenCalled();
      expect(hold.outcome).toBe('asking');
      cleanup();

      // With Desktop macOS authorized marker: mic still starting at 400 ms -> converts to tap!
      Object.defineProperty(window, '__AVIBE_DESKTOP_MIC__', { configurable: true, value: 'authorized' });
      const el2 = await mountFreshDesktop();
      down(el2, 500, 'mouse');
      await elapse(350);
      await flush();
      await elapse(50); // 400 ms, !current.started, micOpenedBefore() === true
      up(el2);
      await flush();
      expect(onTap).toHaveBeenCalledTimes(1);
      expect(hold.outcome).toBeNull();
      expect(holdLogs().at(-1)?.outcome).toBe('hold_tap');
    } finally {
      window.localStorage.removeItem(key);
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_MIC__');
    }
  });

  it('prewarms voice capture synchronously on pointerdown when the voice runtime is already loaded', async () => {
    const prewarm = vi.mocked((await import('../../lib/voiceRecording')).prewarmVoiceCapture);
    prewarm.mockClear();
    const el = await mount();
    down(el);
    // Called synchronously inside onPointerDown (no microtask await) to preserve Safari/WebKit user activation.
    expect(prewarm).toHaveBeenCalledTimes(1);
    up(el);
  });

  it('handles voice runtime load failures in holdReached and startLocked without wedging pressing state', async () => {
    const loadSpy = vi.spyOn(voiceRuntimeLoader, 'loadVoiceRuntime')
      .mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module: voiceRuntime.js'))
      .mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module: voiceRuntime.js'));
    try {
      const el = await mount();
      down(el);
      expect(hold.phase).toBe('pressing');
      await elapse(200);
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('mic-failed');
      expect(pipeline.takes).toHaveLength(0);

      // VoiceOver startLocked failure also resets cleanly.
      act(() => {
        void hold.startLocked();
      });
      await flush();
      expect(hold.phase).toBe('idle');
      expect(hold.outcome).toBe('mic-failed');

      // Subsequent hold succeeds once the chunk is reachable again.
      await holdFor(el);
      expect(pipeline.takes).toHaveLength(1);
      expect(hold.phase).toBe('listening');
    } finally {
      loadSpy.mockRestore();
    }
  });

  it.each([[1_200, 'let go', 'mic-failed', 0], [300, 'let go', null, 1], [1_200, 'slides away', 'mic-failed', 0], [150, 'slides away', null, 0]] as const)(
    'after %d ms he %s while the recording part is on its way: outcome %s, taps %d', async (ms, how, outcome, taps) => {
      let arrive!: (runtime: voiceRuntimeLoader.VoiceRuntime) => void;
      const runtime = await loadVoiceRuntime();
      const loadSpy = vi.spyOn(voiceRuntimeLoader, 'loadVoiceRuntime')
        .mockReturnValue(new Promise((resolve) => { arrive = resolve; }));
      const loadedSpy = vi.spyOn(voiceRuntimeLoader, 'getLoadedVoiceRuntime').mockReturnValue(null);
      try {
        const el = await mount();
        onTap.mockClear();
        telemetry.emit.mockClear();
        down(el);
        await elapse(ms);
        if (how === 'let go') up(el);
        else move(el, 440);
        expect([hold.phase, hold.outcome]).toEqual(['idle', outcome]);
        const failures = telemetry.emit.mock.calls.filter(([event]) => event.entry === 'hold' && event.outcome === 'failed');
        expect(failures).toHaveLength(outcome ? 1 : 0);
        expect(onTap).toHaveBeenCalledTimes(taps);
        // The part that comes now starts nothing for a finger that is gone.
        arrive(runtime);
        await flush();
        expect([hold.phase, pipeline.takes.length]).toEqual(['idle', 0]);
      } finally {
        loadSpy.mockRestore();
        loadedSpy.mockRestore();
      }
    });

  it('drives the pressing ring with CSS (zero per-frame React re-renders) and fires onRingStart once at ringDelayMs', async () => {
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame');
    const onRingStart = vi.fn();
    let renders = 0;
    function CountingHarness() {
      const value = useHoldToTalk({
        send,
        onTap,
        onRingStart,
        gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
      });
      useLayoutEffect(() => {
        renders += 1;
        probe.current = value;
      });
      const { attachSurface, bind } = value;
      return <button type="button" data-testid="held" ref={attachSurface} {...bind} />;
    }
    render(<CountingHarness />);
    await act(async () => undefined);
    const el = screen.getByTestId('held');

    // Fast tap (< ringDelayMs): progress stays 0, ringDurationMs stays null, onRingStart never fires.
    down(el, 500, 'mouse');
    expect(hold.phase).toBe('pressing');
    expect(hold.progress).toBe(0);
    expect(hold.ringDurationMs).toBeNull();
    await elapse(50);
    expect(hold.progress).toBe(0);
    expect(hold.ringDurationMs).toBeNull();
    expect(onRingStart).not.toHaveBeenCalled();
    up(el, 500);
    expect(onTap).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('idle');

    // Full mouse hold (350 ms, ringDelayMs = 100 ms): zero rAF calls, zero per-frame re-renders during the 250 ms fill.
    rafSpy.mockClear();
    down(el, 500, 'mouse');
    expect(hold.phase).toBe('pressing');
    expect(hold.progress).toBe(0);
    expect(hold.ringDurationMs).toBeNull();

    await elapse(100);
    expect(onRingStart).toHaveBeenCalledTimes(1);
    expect(hold.progress).toBe(0.01);
    expect(hold.ringDurationMs).toBe(250);
    const rendersAtRingStart = renders;

    // Step across the entire 250 ms ring-fill window in 16 ms frames: zero additional React renders.
    for (let step = 0; step < 15; step += 1) {
      await elapse(16);
    }
    expect(renders).toBe(rendersAtRingStart);
    expect(rafSpy).not.toHaveBeenCalled();
    expect(hold.progress).toBe(0.01);
    expect(hold.ringDurationMs).toBe(250);

    // Reaching holdMs (350 ms total) snaps progress to 1 and clears ringDurationMs seamlessly.
    await elapse(10);
    await flush();
    expect(hold.progress).toBe(1);
    expect(hold.ringDurationMs).toBeNull();
    up(el, 500);
    await flush();
    rafSpy.mockRestore();
  });

  it('starts the ring immediately on pointerDown when ringDelayMs <= 0', async () => {
    const onRingStart = vi.fn();
    const el = await mount({
      onRingStart,
      gesture: { holdMs: 250, ringDelayMs: 0 },
    });
    down(el, 500, 'mouse');
    expect(onRingStart).toHaveBeenCalledTimes(1);
    expect(hold.progress).toBe(0.01);
    expect(hold.ringDurationMs).toBe(250);
    up(el, 500);
    expect(hold.progress).toBe(0);
    expect(hold.ringDurationMs).toBeNull();
  });

  it('fills PressRing by CSS animation and never closes it: it stands only until the microphone is open', () => {
    const { container, rerender } = render(<PressRing progress={0.01} durationMs={250} />);
    const wrapper = container.firstElementChild as HTMLElement;
    expect(wrapper.style.contain).toBe('layout style');
    const circles = container.querySelectorAll('circle');
    const fill = circles[1] as SVGCircleElement;
    expect(fill.getAttribute('class')).toContain('voice-press-ring-fill');
    expect(fill.style.getPropertyValue('--voice-press-ring-duration')).toBe('250ms');
    expect(Number(fill.style.getPropertyValue('--voice-press-ring-circumference'))).toBeCloseTo(2 * Math.PI * 15, 5);

    expect(Number(fill.style.getPropertyValue('--voice-press-ring-gap'))).toBeCloseTo(2 * Math.PI * 15 * 0.1, 5);
    expect(Number(fill.getAttribute('stroke-dashoffset'))).toBeCloseTo(2 * Math.PI * 15 * 0.1, 5);

    // At holdReached (progress === 1, durationMs === null) or static design frames: no CSS animation class.
    rerender(<PressRing progress={1} durationMs={null} />);
    const full = container.querySelectorAll('circle')[1] as SVGCircleElement;
    expect(full.getAttribute('class')).not.toContain('voice-press-ring-fill');
    expect(Number(full.getAttribute('stroke-dasharray')!.split(' ')[0])).toBeCloseTo(2 * Math.PI * 15 * 0.9, 5);

    rerender(<PressRing progress={0.55} />);
    const snapshot = container.querySelectorAll('circle')[1] as SVGCircleElement;
    expect(snapshot.getAttribute('class')).not.toContain('voice-press-ring-fill');
    expect(snapshot.getAttribute('stroke-dasharray')).toContain(String(2 * Math.PI * 15 * 0.9 * 0.55));
  });
});

describe('macOS Desktop native AVAudioEngine hold-to-talk', () => {
  type DesktopWindow = Window & {
    __AVIBE_DESKTOP_SHELL__?: true;
    __AVIBE_DESKTOP_VOICE__?: 1;
    __AVIBE_DESKTOP_MIC__?: 'authorized' | 'denied' | 'restricted' | 'notDetermined';
    __TAURI_INTERNALS__?: { invoke?: ReturnType<typeof vi.fn> };
  };

  afterEach(() => {
    const win = window as DesktopWindow;
    delete win.__AVIBE_DESKTOP_SHELL__;
    delete win.__AVIBE_DESKTOP_VOICE__;
    delete win.__AVIBE_DESKTOP_MIC__;
    delete win.__TAURI_INTERNALS__;
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: undefined });
  });

  const installDesktopNative = (permissionStateValue: 'granted' | 'prompt' | 'denied' = 'granted') => {
    const invoke = vi.fn(async (cmd: string) => {
      if (cmd === 'desktop_voice_permission') {
        return { state: permissionStateValue === 'prompt' ? 'undetermined' : permissionStateValue };
      }
      if (cmd === 'desktop_voice_start') return { sampleRate: 16_000, early: true };
      if (cmd === 'desktop_voice_stop') return null;
      return null;
    });
    const win = window as DesktopWindow;
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__AVIBE_DESKTOP_MIC__ = permissionStateValue === 'granted' ? 'authorized' : 'notDetermined';
    win.__TAURI_INTERNALS__ = { invoke };
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue(permissionStateValue);
    return invoke;
  };

  it('starts early native capture at mouse_hold_start_ms, stops on early release, and waits for adopt before listening', async () => {
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });
    const invoke = installDesktopNative('granted');
    pipeline.startMs = 120;

    const el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });

    // Short press past 200 ms but released before 350 ms holdMs: early take starts and stops cleanly.
    down(el, 500, 'mouse');
    await elapse(199);
    expect(invoke).not.toHaveBeenCalledWith('desktop_voice_start', expect.anything());
    await elapse(1);
    await flush();
    const earlyCalls = invoke.mock.calls.filter(([cmd]) => cmd === 'desktop_voice_start');
    expect(earlyCalls).toHaveLength(1);
    const shortEarlyTake = (earlyCalls[0][1] as { take: string; early: boolean }).take;
    expect(earlyCalls[0][1]).toMatchObject({ take: shortEarlyTake, early: true });

    up(el, 500);
    await flush();
    expect(invoke).toHaveBeenCalledWith('desktop_voice_stop', { take: shortEarlyTake });
    expect(pipeline.takes).toHaveLength(0);

    // Full hold: adopts early take at 350 ms, keeps phase === 'pressing' until start() resolves!
    invoke.mockClear();
    down(el, 500, 'mouse');
    await elapse(200);
    await flush();
    const holdEarlyCall = invoke.mock.calls.find(([cmd]) => cmd === 'desktop_voice_start');
    expect(holdEarlyCall).toBeDefined();
    const adoptedTakeId = (holdEarlyCall![1] as { take: string }).take;

    await elapse(150);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toEqual({ desktopAdopt: adoptedTakeId });
    // CRITICAL UX: stays in 'pressing' while desktop_voice_adopt awaits first CoreAudio buffer.
    expect(hold.phase).toBe('pressing');

    await elapse(120);
    await flush();
    expect(hold.phase).toBe('listening');

    up(el, 500);
    await flush();
    pipeline.takes[0].resolve('hello desktop');
    await flush();
  });

  it('recovers cleanly to direct nativeCapture when desktopAdopt rejects with NATIVE_HOLD_GONE', async () => {
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });
    installDesktopNative('granted');
    pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });

    const el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(200);
    await flush();

    // Clear startError after the first take's start rejects so the fallback direct take succeeds.
    await elapse(150);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toMatchObject({ desktopAdopt: expect.any(String) });

    pipeline.startError = null;
    await elapse(1);
    await flush();
    expect(pipeline.takes).toHaveLength(2);
    expect(pipeline.takes[1].input.nativeCapture).toBe(true);
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('listening');

    up(el, 500);
    await flush();
    pipeline.takes[1].resolve('recovered');
    await flush();
  });

  it('routes undetermined macOS TCC directly to desktop native capture without calling getUserMedia', async () => {
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });
    installDesktopNative('prompt');
    const getUserMedia = vi.fn();
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia },
    });

    const el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(350);
    await flush();
    await elapse(0);
    await flush();

    expect(getUserMedia).not.toHaveBeenCalled();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    expect(hold.phase).toBe('listening');

    up(el, 500);
    await flush();
    pipeline.takes[0].resolve('prompted natively');
    await flush();
  });

  it('stops adopted desktop mic cleanly without mic-failed when pointer releases while desktop_voice_adopt is pending', async () => {
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });
    const invoke = installDesktopNative('granted');
    pipeline.startMs = 500;

    const el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(200);
    await flush();
    const earlyTakeId = (invoke.mock.calls.find(([cmd]) => cmd === 'desktop_voice_start')![1] as { take: string }).take;

    // Hold reaches 350 ms -> starts adoption, still pending in 'pressing'.
    await elapse(150);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toEqual({ desktopAdopt: earlyTakeId });
    expect(hold.phase).toBe('pressing');

    // Release while adopt is still pending: mic stops cleanly, phase returns to idle, zero mic-failed.
    up(el, 500);
    await flush();
    expect(invoke).toHaveBeenCalledWith('desktop_voice_stop', { take: earlyTakeId });
    expect(pipeline.takes[0].abort).toHaveBeenCalled();
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).not.toBe('mic-failed');
  });

  it('never starts early desktop capture on prompt/denied TCC, missing consent, or unavailable ASR, and stops early take on slop cancel', async () => {
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });

    // 1) Prompt TCC
    const invokePrompt = installDesktopNative('prompt');
    let el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(250);
    await flush();
    expect(invokePrompt).not.toHaveBeenCalledWith('desktop_voice_start', expect.anything());
    up(el, 500);
    await flush();
    cleanup();

    // 2) Denied TCC
    const invokeDenied = installDesktopNative('denied');
    el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(250);
    await flush();
    expect(invokeDenied).not.toHaveBeenCalledWith('desktop_voice_start', expect.anything());
    up(el, 500);
    await flush();
    cleanup();

    // 3) Missing consent
    pipeline.asr.consent = null;
    noteVoiceStatus({ available: true, consent: null });
    const invokeNoConsent = installDesktopNative('granted');
    el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(250);
    await flush();
    expect(invokeNoConsent).not.toHaveBeenCalledWith('desktop_voice_start', expect.anything());
    up(el, 500);
    await flush();
    cleanup();
    pipeline.asr.consent = 'granted';
    noteVoiceStatus({ available: true, consent: 'granted' });

    // 4) Unavailable ASR
    pipeline.asr.available = false;
    const invokeUnavail = installDesktopNative('granted');
    el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(250);
    await flush();
    expect(invokeUnavail).not.toHaveBeenCalledWith('desktop_voice_start', expect.anything());
    up(el, 500);
    await flush();
    cleanup();
    pipeline.asr.available = true;

    // 5) Slop slide-cancel before holdMs stops the early take cleanly.
    const invokeSlop = installDesktopNative('granted');
    el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(200);
    await flush();
    const earlyTakeId = (invokeSlop.mock.calls.find(([cmd]) => cmd === 'desktop_voice_start')![1] as { take: string }).take;
    // Slide past mouse slop threshold (before 350 ms holdMs).
    move(el, 500 - 40);
    await flush();
    expect(invokeSlop).toHaveBeenCalledWith('desktop_voice_stop', { take: earlyTakeId });
    expect(hold.phase).toBe('idle');
  });

  it('falls back to Web Audio getUserMedia on macOS Desktop when app_hold is false', async () => {
    pipeline.asr.appHold = false;
    noteAppVoice({ app_hold: false, mouse_hold_start_ms: 200 });
    const invoke = installDesktopNative('granted');
    native.capture.mockReturnValue(false);
    native.permission.mockResolvedValue(null);

    const stopTrack = vi.fn();
    const getUserMedia = vi.fn(async () => ({ getTracks: () => [{ stop: stopTrack }] }) as unknown as MediaStream);
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia },
    });

    const el = await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    down(el, 500, 'mouse');
    await elapse(200);
    await flush();
    expect(invoke).not.toHaveBeenCalledWith('desktop_voice_start', expect.anything());
    expect(getUserMedia).toHaveBeenCalledOnce();

    await elapse(150);
    await flush();
    await elapse(0);
    await flush();
    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBeUndefined();
    expect(pipeline.takes[0].input.stream).toBeDefined();

    up(el, 500);
    await flush();
    pipeline.takes[0].resolve('web audio fallback');
    await flush();
  });

  it('supports startLocked and cancel-undo resume on macOS Desktop native capture', async () => {
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });
    installDesktopNative('granted');

    await mount({ gesture: MOUSE_HOLD_GESTURE, holdSurface: 'composer' });
    await act(async () => {
      hold.startLocked();
    });
    await flush();
    await elapse(0);
    await flush();

    expect(pipeline.takes).toHaveLength(1);
    expect(pipeline.takes[0].input.nativeCapture).toBe(true);
    expect(hold.phase).toBe('locked');

    // Feed live words, cancel locked take, then undo within 5 s to resume natively.
    await act(async () => {
      pipeline.takes[0].input.onPreviewParts?.({ text: 'first part', stash: '' });
    });
    await act(async () => {
      hold.cancelLocked();
    });
    await flush();
    expect(hold.phase).toBe('idle');
    expect(hold.canUndoCancel).toBe(true);

    await act(async () => {
      hold.undoCancel();
    });
    await flush();
    await elapse(0);
    await flush();

    expect(pipeline.takes).toHaveLength(2);
    expect(pipeline.takes[1].input.nativeCapture).toBe(true);
    expect(hold.phase).toBe('locked');

    await act(async () => {
      hold.sendLocked();
    });
    await flush();
    pipeline.takes[1].resolve('second part');
    await flush();
  });
});

describe('sendMetadata captured at press (revise-latest held_revision)', () => {
  const PHONE_BOX = new DOMRect(16, 768, 358, 60);
  const pointOf = (target: 'cancel' | 'lock' | 'edit') => {
    const g = hold.geo!;
    const pt = g.t[target];
    return { x: g.rootLeft + pt.x, y: g.rootBottom - pt.b };
  };
  const mountArc = async (options: Partial<HoldToTalkOptions> = {}) => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 844 });
    return mount({
      arcAnchor: () => PHONE_BOX,
      bounds: () => PHONE_BOX,
      ...options,
    });
  };
  const v = (revision: number) => ({ held_revision: { message_id: 'm1', revision } });

  it('captures at press (before holdMs) and sends press version on release even if v2 lands while talking', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    // Rewrite lands before the hold threshold even fires!
    current = v(2);
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();

    // Another rewrite lands while speaking.
    current = v(3);
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes[0].resolve('ship it'));
    await flush();

    expect(send).toHaveBeenCalledExactlyOnceWith('ship it', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });
  });

  it('carries the press version through slide-to-Lock and locked Send', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();

    current = v(2);
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    current = v(3);
    await elapse(600);
    act(() => hold.sendLocked());
    await flush();
    await act(async () => pipeline.takes[0].resolve('locked reply'));
    await flush();

    expect(send).toHaveBeenCalledExactlyOnceWith('locked reply', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });
  });

  it('carries the press version through an interrupted card Send and through a retried transcription', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({
      onSystemInterrupt: 'interrupt',
      sendMetadata: () => current,
    });

    // 1) Interrupted by system -> tap Send on interrupted card keeps v1.
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    speak('interrupted words');
    current = v(2);
    await elapse(600);
    fireEvent.pointerCancel(el, { pointerId: 1 });
    await flush();
    await act(async () => pipeline.takes[0].resolve('interrupted words'));
    await flush();
    expect(hold.phase).toBe('interrupted');

    current = v(3);
    act(() => hold.sendInterrupted());
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('interrupted words', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });

    // 2) Transcription fails -> interrupted -> retry() resolves -> sends v1 (press version of take 2 = v3).
    send.mockClear();
    current = v(3);
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    current = v(4);
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes[1].reject(new VoiceTranscriptionError('network')));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.canRetry).toBe(true);

    current = v(5);
    pipeline.takes[1].retry.mockResolvedValueOnce('retried words');
    act(() => hold.retry());
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('retried words', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 3 },
    });
  });

  it('keeps the FIRST press version across a continued take (cancel locked -> undo -> resume with priorTakes)', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();

    // Slide to Lock without live preview so cancelling while locked creates priorTakes + priorPromise.
    current = v(2);
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    act(() => hold.cancelLocked());
    expect(hold.canUndoCancel).toBe(true);

    // Undo after another rewrite lands: resumed take continues the first press (v1).
    current = v(3);
    act(() => hold.undoCancel());
    await flush();
    await elapse(0);
    await flush();
    expect(hold.phase).toBe('locked');
    expect(pipeline.takes).toHaveLength(2);

    current = v(4);
    act(() => hold.sendLocked());
    await flush();
    await act(async () => {
      pipeline.takes[0].resolve('first half');
      pipeline.takes[1].resolve('second half');
    });
    await flush();

    expect(send).toHaveBeenCalledExactlyOnceWith('first half second half', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });
  });

  it('keeps the first press version when undo falls back to an interrupted card (detached priors, take.current === null)', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    speak('spoken before busy undo');

    current = v(2);
    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    act(() => hold.cancelLocked());

    // Another capture holds the mic when Undo is tapped -> restores as interrupted without starting a new take.
    pipeline.captureActive = true;
    current = v(3);
    act(() => hold.undoCancel());
    expect(hold.phase).toBe('interrupted');

    act(() => hold.sendInterrupted());
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('spoken before busy undo', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });
  });

  it('leaves nothing behind after a tap or a press given back on slop move: next press uses its own value', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    // Press at v1 -> released before holdMs (tap).
    down(el, 798, 'touch');
    await elapse(50);
    up(el, 798);
    expect(onTap).toHaveBeenCalledTimes(1);

    // Press at v2 -> moved past slopPx (given back to page).
    current = v(2);
    down(el, 798, 'touch');
    move(el, 798 - 30);
    expect(hold.phase).toBe('idle');

    // Real press at v3 -> sends v3.
    current = v(3);
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    current = v(4);
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes[0].resolve('from press 3'));
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('from press 3', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 3 },
    });

    // Tap at v4, then real press with nothing captured -> sends exact { input: 'voice' }.
    send.mockClear();
    current = v(4);
    down(el, 798, 'touch');
    up(el, 798);

    current = null;
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    current = v(5);
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes[1].resolve('no held'));
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('no held', { input: 'voice' });
    expect('held_revision' in send.mock.calls[0][1]).toBe(false);
  });

  it('omits extra metadata when nothing was captured at press even if a version is present at send time', async () => {
    let current: Record<string, unknown> | null = null;
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    current = v(2);
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes[0].resolve('spoken without press revision'));
    await flush();

    expect(send).toHaveBeenCalledExactlyOnceWith('spoken without press revision', { input: 'voice' });
    expect('held_revision' in send.mock.calls[0][1]).toBe(false);
  });

  it('hands off to onEdit without calling send or leaking captured metadata to the next press', async () => {
    let current: Record<string, unknown> | null = v(1);
    const onEdit = vi.fn();
    const el = await mountArc({ onEdit, sendMetadata: () => current });

    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    current = v(2);
    await elapse(600);
    const edit = pointOf('edit');
    move(el, edit.y, edit.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: edit.x, clientY: edit.y });
    await flush();
    await act(async () => pipeline.takes[0].resolve('draft words'));
    await flush();

    expect(onEdit).toHaveBeenCalledExactlyOnceWith('draft words');
    expect(send).not.toHaveBeenCalled();
    expect(hold.phase).toBe('idle');
  });

  it('keeps the first press version when a card without a take is cancelled and undone once more', async () => {
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    speak('kept');
    current = v(2);

    const lock = pointOf('lock');
    move(el, lock.y, lock.x);
    fireEvent.pointerUp(el, { pointerId: 1, clientX: lock.x, clientY: lock.y });
    expect(hold.phase).toBe('locked');

    act(() => hold.cancelLocked());
    pipeline.captureActive = true;
    act(() => hold.undoCancel());
    expect(hold.phase).toBe('interrupted');

    // Cancel and undo the take-less interrupted card once more, then fail send once and retry Send.
    act(() => hold.cancelLocked());
    act(() => hold.undoCancel());
    expect(hold.phase).toBe('interrupted');

    send.mockResolvedValueOnce(false);
    act(() => hold.sendInterrupted());
    await flush();
    act(() => hold.sendInterrupted());
    await flush();

    // Subsequent press with nothing captured must not inherit the prior detached metadata.
    pipeline.captureActive = false;
    current = null;
    down(el, 798, 'touch');
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes.at(-1)!.resolve('next take'));
    await flush();

    expect(
      send.mock.calls.map(([, m]) => (m.held_revision as { revision: number } | undefined)?.revision ?? null),
    ).toEqual([1, 1, null]);
  });

  it('carries the press version on Android native capture', async () => {
    native.android.mockReturnValue(true);
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('granted');
    let current: Record<string, unknown> | null = v(1);
    const el = await mountArc({ sendMetadata: () => current });

    down(el, 798, 'touch');
    current = v(2);
    await elapse(200);
    await flush();
    await elapse(0);
    await flush();
    await elapse(600);
    up(el, 798);
    await flush();
    await act(async () => pipeline.takes[0].resolve('android words'));
    await flush();

    expect(send).toHaveBeenCalledExactlyOnceWith('android words', {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });
  });

  it.each([false, true])("carries the press version on the App's own take (adoptHold) and on restartTake, gone=%s", async (gone) => {
    const meta = document.createElement('meta');
    meta.setAttribute('name', 'viewport');
    meta.setAttribute('content', 'width=device-width, initial-scale=1.0, viewport-fit=cover');
    document.head.append(meta);
    native.hold.mockReturnValue(true);
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('granted');
    let current: Record<string, unknown> | null = v(1);
    const el = await mount({ sendMetadata: () => current });
    el.getBoundingClientRect = () => new DOMRect(0, 470, 300, 60);
    document.elementFromPoint = () => el;
    try {
      await flush();
      await elapse(20);
      await flush();
      if (gone) pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });
      down(el);
      current = v(2);
      await elapse(200);
      const surface = native.surfaces.mock.calls.at(-1)![0][0].id;
      act(() => {
        for (const listener of [...native.holdListeners]) {
          listener({ phase: 'recognised', take: 'n1', surface });
        }
      });
      pipeline.startError = null;
      await flush();
      await elapse(0);
      await flush();
      await flush();
      await elapse(0);
      await flush();
      expect(pipeline.takes).toHaveLength(gone ? 2 : 1);
      await elapse(700);
      up(el);
      await flush();
      await act(async () => pipeline.takes.at(-1)!.resolve('app hold words'));
      await flush();

      expect(send).toHaveBeenCalledExactlyOnceWith('app hold words', {
        input: 'voice',
        held_revision: { message_id: 'm1', revision: 1 },
      });
    } finally {
      meta.remove();
    }
  });

  it.each([false, true])('carries the press version on macOS Desktop native capture and on restartTake, gone=%s', async (gone) => {
    const win = window as unknown as Record<string, unknown>;
    noteAppVoice({ app_hold: true, mouse_hold_start_ms: 200 });
    Object.assign(win, {
      __AVIBE_DESKTOP_SHELL__: true,
      __AVIBE_DESKTOP_VOICE__: 1,
      __AVIBE_DESKTOP_MIC__: 'authorized',
      __TAURI_INTERNALS__: {
        invoke: vi.fn(async (cmd: string) => (
          cmd === 'desktop_voice_permission'
            ? { state: 'granted' }
            : cmd === 'desktop_voice_start'
              ? { sampleRate: 16000, early: true }
              : null
        )),
      },
    });
    native.capture.mockReturnValue(true);
    native.permission.mockResolvedValue('granted');
    let current: Record<string, unknown> | null = v(1);
    try {
      if (gone) pipeline.startError = Object.assign(new Error('gone'), { name: NATIVE_HOLD_GONE });
      const el = await mount({
        gesture: MOUSE_HOLD_GESTURE,
        holdSurface: 'composer',
        sendMetadata: () => current,
      });
      down(el, 500, 'mouse');
      current = v(2);
      await elapse(200);
      await flush();
      await elapse(150);
      await flush();
      pipeline.startError = null;
      await elapse(1);
      await flush();
      await elapse(0);
      await flush();
      expect(pipeline.takes).toHaveLength(gone ? 2 : 1);
      await elapse(900);
      up(el, 500);
      await flush();
      await act(async () => pipeline.takes.at(-1)!.resolve('desktop native words'));
      await flush();

      expect(send).toHaveBeenCalledExactlyOnceWith('desktop native words', {
        input: 'voice',
        held_revision: { message_id: 'm1', revision: 1 },
      });
    } finally {
      for (const key of ['__AVIBE_DESKTOP_SHELL__', '__AVIBE_DESKTOP_VOICE__', '__AVIBE_DESKTOP_MIC__', '__TAURI_INTERNALS__']) {
        delete win[key];
      }
      noteAppVoice({ app_hold: true, mouse_hold_start_ms: undefined });
    }
  });

  it('isolates live text, stash, clock ticks, and slide targets from host re-renders when isolateLiveState is true', async () => {
    const send = vi.fn(async () => true);
    let hostRenders = 0;
    let overlayRenders = 0;
    let latestLive = { text: '', stash: '', seconds: 0, over: 'home' as string };

    function OverlayChild({ liveStore }: { liveStore: ReturnType<typeof useHoldToTalk>['liveStore'] }) {
      const live = useHoldLive(liveStore, { text: '', stash: '', seconds: 0, over: 'home' });
      useLayoutEffect(() => {
        overlayRenders += 1;
        latestLive = live;
      });
      return <div data-testid="overlay">{live.text}{live.stash}:{live.seconds}:{live.over}</div>;
    }

    function IsolatedHost() {
      const value = useHoldToTalk({
        send,
        isolateLiveState: true,
        bounds: () => new DOMRect(0, 700, 390, 56),
        arcAnchor: () => new DOMRect(0, 700, 390, 56),
      });
      useLayoutEffect(() => {
        hostRenders += 1;
        probe.current = value;
      });
      const { attachSurface, bind, liveStore } = value;
      return (
        <div>
          <button type="button" data-testid="held" ref={attachSurface} {...bind} />
          <OverlayChild liveStore={liveStore} />
        </div>
      );
    }

    render(<IsolatedHost />);
    await act(async () => undefined);
    const el = screen.getByTestId('held');
    await holdFor(el, 200);

    // First word transitions listening -> recording (1 coarse phase render), after that host stays still.
    await act(async () => {
      pipeline.takes[0].input.onPreviewParts?.({ text: '第一句', stash: '' });
    });
    expect(probe.current?.phase).toBe('recording');
    const hostAfterRecording = hostRenders;
    const overlayAfterRecording = overlayRenders;

    // 20 rapid preview updates + 3 seconds of clock ticks: literally 0 host re-renders.
    for (let i = 1; i <= 20; i += 1) {
      await act(async () => {
        pipeline.takes[0].input.onPreviewParts?.({ text: `第一句`, stash: `字${i}` });
      });
    }
    await elapse(3_000);
    expect(hostRenders).toBe(hostAfterRecording);
    expect(overlayRenders).toBeGreaterThan(overlayAfterRecording + 20);
    expect(latestLive).toMatchObject({ text: '第一句', stash: '字20', seconds: 3, over: 'home' });

    // Sliding into Lock target (left-up, non-armed) also updates overlay without re-rendering host.
    const geo = probe.current!.geo!;
    const lockY = geo.H - geo.t.lock.b;
    act(() => {
      fireEvent.pointerMove(el, { pointerId: 1, clientX: geo.t.lock.x, clientY: lockY });
    });
    expect(hostRenders).toBe(hostAfterRecording);
    expect(latestLive.over).toBe('lock');
    act(() => {
      fireEvent.pointerMove(el, { pointerId: 1, clientX: 195, clientY: 720 });
    });
    expect(hostRenders).toBe(hostAfterRecording);
    expect(latestLive.over).toBe('home');

    // Metrics from dictation.metrics() are forwarded on dictation_finalized.
    (pipeline.takes[0] as unknown as { metrics: () => unknown }).metrics = () => ({
      realtime: true,
      firstPreviewMs: 420,
      stopToFinalMs: 680,
    });
    up(el, 720);
    await act(async () => pipeline.takes[0].resolve('第一句完成'));
    await flush();

    const finalized = telemetry.emit.mock.calls
      .map(([event]) => event)
      .filter((event) => event.event === 'dictation_finalized' && event.outcome === 'sent');
    expect(finalized.at(-1)).toMatchObject({
      realtime: true,
      firstPreviewMs: 420,
      stopToFinalMs: 680,
    });
  });

  it('accepts a new hold immediately while an earlier send awaits the server, preserves FIFO send order, and isolates both outcomes', async () => {
    let settleFirst!: (ok: boolean) => void;
    let settleSecond!: (ok: boolean) => void;
    send
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }))
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleSecond = resolve; }));

    const el = await mount({ keep: () => ({ target: 'ses_a' }) });
    await holdFor(el);
    await speak('第一句');
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句完整'));
    await flush();

    // Words of take #1 have left for the server (POST /messages delayed 10 s); finalizing is done.
    expect(send).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('settling');

    // 2 s later, user starts a second hold while take #1's send is still in flight.
    await elapse(2_000);
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(2);
    expect(hold.phase).toBe('listening');
    expect(hold.text).toBe('');
    expect(hold.outcome).toBeNull();

    await speak('第二句');
    expect(hold.phase).toBe('recording');
    expect(hold.text).toBe('第二句');

    // Release and finish transcribing take #2 BEFORE take #1's slow send returns:
    // take #2 must wait behind take #1 in FIFO order rather than overtaking it on the wire.
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[1].resolve('第二句完整'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);
    expect(hold.phase).toBe('settling');

    // Once take #1 settles, take #1 lands silently (no 'sent' outcome overriding take #2) and
    // take #2 immediately leaves for the server in strict FIFO order.
    await act(async () => settleFirst(true));
    await flush();
    expect(pipeline.takes[0].landed).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledTimes(2);
    expect(send).toHaveBeenNthCalledWith(2, '第二句完整', {
      input: 'voice',
      client_message_id: expect.any(String),
    });
    expect(hold.phase).toBe('settling');
    expect(hold.outcome).toBeNull();

    await act(async () => settleSecond(true));
    await flush();
    expect(pipeline.takes[1].landed).toHaveBeenCalledOnce();
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('sent');
  });

  it('detaches a failed earlier send to pending voice messages with no card or haptic over a running hold', async () => {
    const onUnsentAway = vi.fn();
    let settleFirst!: (ok: boolean) => void;
    send
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }))
      .mockResolvedValueOnce(true);

    const el = await mount({ keep: () => ({ target: 'ses_a' }), onUnsentAway });
    await holdFor(el);
    await speak('第一句会失败');
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句会失败'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);

    // Start take #2 while take #1's send is still pending.
    await elapse(2_000);
    await holdFor(el);
    await speak('第二句继续');
    expect(hold.phase).toBe('recording');
    expect(hold.text).toBe('第二句继续');
    native.impact.mockClear();
    native.notify.mockClear();

    // Take #1 fails on the server: its dictation detaches to pending voice messages, never interrupts
    // or vibrates over #2, and never changes #2's text or phase.
    await act(async () => settleFirst(false));
    await flush();
    expect(pipeline.takes[0].detach).toHaveBeenCalledOnce();
    // Nothing on the screen says it of the first one: whoever holds this surface has to.
    expect(onUnsentAway).toHaveBeenCalledExactlyOnceWith(true);
    expect(pipeline.takes[0].landed).not.toHaveBeenCalled();
    expect(native.impact).not.toHaveBeenCalled();
    expect(native.notify).not.toHaveBeenCalled();
    expect(hold.phase).toBe('recording');
    expect(hold.interruptReason).toBeNull();
    expect(hold.outcome).toBeNull();
    expect(hold.text).toBe('第二句继续');

    // Take #2 completes and sends only its own words.
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[1].resolve('第二句继续'));
    await flush();
    expect(send).toHaveBeenNthCalledWith(2, '第二句继续', {
      input: 'voice',
      client_message_id: expect.any(String),
    });
    expect(pipeline.takes[1].landed).toHaveBeenCalledOnce();
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('sent');
  });

  it('does not send a queued follow-up take after unmount and leaves it detached in pending voice messages', async () => {
    const onUnsentAway = vi.fn();
    let settleFirst!: (ok: boolean) => void;
    send
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }))
      .mockResolvedValueOnce(true);

    const view = render(<Harness send={send} onTap={onTap} onUnsentAway={onUnsentAway} keep={() => ({ target: 'ses_a' })} />);
    const el = view.getByTestId('held');
    await flush();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);

    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[1].resolve('第二句待发'));
    await flush();
    // Take #2 is waiting behind take #1 in the FIFO queue.
    expect(send).toHaveBeenCalledTimes(1);

    // Leaving the page detaches both takes; when take #1 lands, take #2 must NOT send off-page.
    view.unmount();
    expect(pipeline.takes[1].detach).toHaveBeenCalled();
    await act(async () => settleFirst(true));
    await flush();
    expect(pipeline.takes[0].landed).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledTimes(1);
    // The first went, the second did not, and its card is gone with the page.
    expect(onUnsentAway).toHaveBeenCalledExactlyOnceWith(true);
  });

  it('re-attaches a slow send when a press over it ends as a tap or scroll, preserving sent and send-failed outcomes', async () => {
    let settleFirst!: (ok: boolean) => void;
    send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }));

    const el = await mount({ keep: () => ({ target: 'ses_a' }) });
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect(hold.phase).toBe('settling');

    // Tap (< holdMs) while take #1 is awaiting the server: re-attaches take #1 preserving text & seconds.
    down(el);
    await elapse(50);
    up(el);
    await flush();
    expect(onTap).toHaveBeenCalledOnce();
    expect(hold.phase).toBe('settling');
    expect(hold.text).toBe('第一句');
    expect(hold.seconds).toBe(1);
    await act(async () => settleFirst(false));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('send-failed');
    expect(hold.text).toBe('第一句');

    // Retry and start a scroll (move past slopPx) while awaiting server: re-attaches so 'sent' toast still shows.
    let settleRetry!: (ok: boolean) => void;
    send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleRetry = resolve; }));
    await act(async () => hold.sendInterrupted());
    await flush();
    expect(hold.phase).toBe('settling');
    down(el);
    move(el, 530); // > 10px slop -> press returned to page scroll
    await flush();
    expect(hold.phase).toBe('settling');
    await act(async () => settleRetry(true));
    await flush();
    expect(hold.phase).toBe('idle');
    expect(hold.outcome).toBe('sent');
  });

  it('refuses a follow-up hold over a send whose full words are not backed by its own keeper (no keep or Cancel+Undo prefix)', async () => {
    let settleKeepLess!: (ok: boolean) => void;
    send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleKeepLess = resolve; }));

    // 1. Keep-less surface (e.g. unsaved pending topic before adoption): acceptsPress stays false.
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('待建话题首句'));
    await flush();
    expect(hold.phase).toBe('settling');
    expect(hold.acceptsPress).toBe(false);
    await holdFor(el);
    expect(pipeline.takes).toHaveLength(1);
    await act(async () => settleKeepLess(false));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('send-failed');
    expect(hold.text).toBe('待建话题首句');
  });

  it('detaches a queued follow-up take quietly to pending voice messages when App Lock engages before its turn', async () => {
    let revision = 9000;
    const lock = (locked: boolean) => act(() => {
      Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: ++revision, locked } });
      window.dispatchEvent(new Event('avibe:voice-lock'));
    });
    let settleFirst!: (ok: boolean) => void;
    send
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }))
      .mockResolvedValueOnce(true);

    try {
      lock(false);
      const el = await mount({ keep: () => ({ target: 'ses_a' }) });
      await holdFor(el);
      await elapse(1_000);
      up(el);
      await act(async () => pipeline.takes[0].resolve('第一句'));
      await flush();

      await holdFor(el);
      await elapse(1_000);
      up(el);
      await act(async () => pipeline.takes[1].resolve('锁屏前第二句'));
      await flush();
      expect(send).toHaveBeenCalledTimes(1);

      lock(true);
      await act(async () => settleFirst(true));
      await flush();
      expect(send).toHaveBeenCalledTimes(1);
      expect(pipeline.takes[1].detach).toHaveBeenCalledOnce();
      expect(hold.phase).toBe('idle');
      expect(hold.interruptReason).toBeNull();
    } finally {
      Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__');
    }
  });

  it('detaches a suspended failed send when the surface unmounts before the follow-up press ends', async () => {
    const onUnsentAway = vi.fn();
    let settleFirst!: (ok: boolean) => void;
    send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }));

    const view = render(<Harness send={send} onTap={onTap} onUnsentAway={onUnsentAway} keep={() => ({ target: 'ses_a' })} />);
    const el = view.getByTestId('held');
    await flush();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('断前的话'));
    await flush();
    expect(send).toHaveBeenCalledTimes(1);

    // Begin follow-up press (suspends take #1), then take #1 fails before the finger lifts, then unmount.
    down(el);
    await act(async () => settleFirst(false));
    await flush();
    expect(pipeline.takes[0].detach).not.toHaveBeenCalled();

    expect(onUnsentAway).not.toHaveBeenCalled();

    view.unmount();
    expect(pipeline.takes[0].detach).toHaveBeenCalledOnce();
    expect(onUnsentAway).toHaveBeenCalledExactlyOnceWith(true);
  });

  it('tells nothing of an earlier send while the next words are still being found, and is right again after a tap over a send', async () => {
    let settleSecond!: (ok: boolean) => void;
    send.mockResolvedValueOnce(true).mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleSecond = resolve; }));
    const el = await mount({ keep: () => ({ target: 'ses_a' }) });
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect([hold.phase, hold.sendOut]).toEqual(['idle', false]);

    await holdFor(el);
    await elapse(1_000);
    up(el);
    await flush();
    expect([hold.phase, hold.sendOut]).toEqual(['settling', false]);
    await act(async () => pipeline.takes[1].resolve('第二句'));
    await flush();
    expect([hold.phase, hold.sendOut]).toEqual(['settling', true]);

    down(el);
    await elapse(50);
    up(el);
    await flush();
    expect([hold.phase, hold.sendOut]).toEqual(['settling', true]);
    await act(async () => settleSecond(false));
    await flush();
    expect([hold.phase, hold.sendOut]).toEqual(['interrupted', false]);
  });

  it('tells a send out from one that waits behind another, and keeps nothing of a take thrown away meanwhile', async () => {
    const onUnsentAway = vi.fn();
    const settle: Array<(ok: boolean) => void> = [];
    send.mockImplementation(() => new Promise<boolean>((resolve) => { settle.push(resolve); }));

    const el = await mount({ keep: () => ({ target: 'ses_a' }), onUnsentAway });
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect([hold.phase, hold.sendOut]).toEqual(['settling', true]);

    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[1].resolve('第二句'));
    await flush();
    // It waits its turn: no message of it has left, so its card has to stay.
    expect([hold.phase, hold.sendOut, settle.length]).toEqual(['settling', false, 1]);

    await act(async () => settle[0](true));
    await flush();
    expect([hold.phase, hold.sendOut, settle.length]).toEqual(['settling', true, 2]);

    // Its Bot was removed, say: the recording is gone, and the send fails.
    act(() => hold.discard());
    await act(async () => settle[1](false));
    await flush();
    expect(onUnsentAway).toHaveBeenCalledExactlyOnceWith(false);
  });

  it('keeps startLocked from detaching a slow send when another capture is already active, and preserves non-detachable Cancel+Undo words on App Lock', async () => {
    let settleFirst!: (ok: boolean) => void;
    send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleFirst = resolve; }));

    const el = await mount({ keep: () => ({ target: 'ses_a' }) });
    await holdFor(el);
    await elapse(1_000);
    up(el);
    await act(async () => pipeline.takes[0].resolve('第一句'));
    await flush();
    expect(hold.phase).toBe('settling');

    // Another capture holds the microphone: startLocked must refuse without detaching take #1.
    pipeline.captureActive = true;
    await act(async () => { await hold.startLocked(); });
    pipeline.captureActive = false;
    expect(hold.phase).toBe('settling');
    await act(async () => settleFirst(false));
    await flush();
    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('send-failed');
    expect(hold.text).toBe('第一句');
    act(() => hold.discard());
    await flush();

    // App Lock on a queued non-detachable Cancel+Undo take keeps full words on send-failed card.
    let revision = 9500;
    const lock = (locked: boolean) => act(() => {
      Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: ++revision, locked } });
      window.dispatchEvent(new Event('avibe:voice-lock'));
    });
    let settleA!: (ok: boolean) => void;
    send
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { settleA = resolve; }))
      .mockResolvedValueOnce(true);
    try {
      lock(false);
      await holdFor(el);
      await elapse(1_000);
      up(el);
      await act(async () => pipeline.takes.at(-1)!.resolve('前一句'));
      await flush();

      // Start take #2 locked -> speak part one -> Cancel -> Undo -> speak part two -> Send.
      await act(async () => { await hold.startLocked(); });
      await flush();
      await speak('前半句');
      await elapse(1_500);
      act(() => hold.cancelLocked());
      await flush();
      act(() => hold.undoCancel());
      await flush();
      await speak('后半句');
      await elapse(1_000);
      act(() => hold.sendLocked());
      await act(async () => pipeline.takes.at(-1)!.resolve('后半句'));
      await flush();
      expect(send).toHaveBeenCalledTimes(2); // 1 from earlier + 1 from 前一句

      lock(true);
      await act(async () => settleA(true));
      await flush();
      expect(hold.phase).toBe('interrupted');
      expect(hold.interruptReason).toBe('send-failed');
      expect(hold.text).toContain('前半句');
      expect(hold.text).toContain('后半句');
    } finally {
      Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__');
    }
  });
});

describe('iOS voicePermissionRequest under Lockdown Mode and normal mode', () => {
  it('asks via voice.requestPermission (never getUserMedia) when capability is present, both under Lockdown Mode and with Lockdown off', async () => {
    const originalMedia = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');
    const originalAudio = Object.getOwnPropertyDescriptor(globalThis, 'AudioContext');
    const originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks');
    const originalIdb = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');
    try {
      for (const lockdown of [true, false]) {
        cleanup();
        pipeline.takes.length = 0;
        native.capture.mockReturnValue(true);
        native.hold.mockReturnValue(true);
        native.canRequestPermission.mockReturnValue(true);
        let perm: 'prompt' | 'granted' | 'denied' = 'prompt';
        native.permission.mockImplementation(async () => perm);
        native.requestPermission.mockReset().mockImplementation(async () => {
          perm = 'granted';
          return 'granted';
        });

        const getUserMedia = vi.fn();
        if (lockdown) {
          Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: undefined });
          Object.defineProperty(globalThis, 'AudioContext', { configurable: true, value: undefined });
          Object.defineProperty(navigator, 'locks', { configurable: true, value: undefined });
          Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: undefined });
        } else {
          Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
        }

        const el = await mount();
        // First hold prompts via voice.requestPermission -> asking, next hold records natively.
        await holdFor(el);
        expect(native.requestPermission).toHaveBeenCalledOnce();
        expect(getUserMedia).not.toHaveBeenCalled();
        expect(hold.outcome).toBe('asking');
        expect(pipeline.takes).toHaveLength(0);
        up(el, 720);
        await flush();

        // Next hold records natively for >= 500 ms and sends cleanly even without mediaDevices/AudioContext/locks/indexedDB.
        await holdFor(el);
        expect(pipeline.takes).toHaveLength(1);
        expect(pipeline.takes[0].input.nativeCapture).toBe(true);
        await elapse(1_000);
        up(el, 720);
        await act(async () => pipeline.takes[0].resolve('spoken under lockdown'));
        await flush();
        expect(send).toHaveBeenCalledWith('spoken under lockdown', expect.anything());
        expect(hold.outcome).toBe('sent');
      }
    } finally {
      if (originalMedia) Object.defineProperty(navigator, 'mediaDevices', originalMedia);
      if (originalAudio) Object.defineProperty(globalThis, 'AudioContext', originalAudio);
      else Reflect.deleteProperty(globalThis, 'AudioContext');
      if (originalLocks) Object.defineProperty(navigator, 'locks', originalLocks);
      else Reflect.deleteProperty(navigator, 'locks');
      if (originalIdb) Object.defineProperty(globalThis, 'indexedDB', originalIdb);
      else Reflect.deleteProperty(globalThis, 'indexedDB');
    }
  });

  it('keeps voice consent ahead of voice.requestPermission and maps denied and inactive-prompt identically to today', async () => {
    native.capture.mockReturnValue(true);
    native.canRequestPermission.mockReturnValue(true);
    native.permission.mockResolvedValue('prompt');
    pipeline.asr.consent = null;

    // Consent comes first: undecided consent never calls voice.requestPermission.
    const el = await mount();
    await holdFor(el);
    expect(native.requestPermission).not.toHaveBeenCalled();
    up(el, 720);
    await flush();

    // Once consented, denied maps to 'denied' (today's copy & telemetry).
    cleanup();
    closeVoiceConsent();
    pipeline.asr.consent = 'granted';
    const el2 = await mount();
    native.requestPermission.mockResolvedValueOnce('denied');
    await holdFor(el2);
    await flush();
    expect(native.requestPermission).toHaveBeenCalledTimes(1);
    expect(hold.outcome).toBe('denied');
    up(el2, 720);
    await flush();

    // Inactive / App Lock returning 'prompt' maps to 'mic-failed' (today's copy).
    native.requestPermission.mockResolvedValueOnce('prompt');
    await holdFor(el2);
    await flush();
    expect(native.requestPermission).toHaveBeenCalledTimes(2);
    expect(hold.outcome).toBe('mic-failed');
    up(el2, 720);
    await flush();

    // VoiceOver startLocked also uses voice.requestPermission and never calls getUserMedia.
    const getUserMedia = vi.fn();
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
    native.requestPermission.mockResolvedValueOnce('denied');
    await act(async () => { await hold.startLocked(); });
    await flush();
    expect(native.requestPermission).toHaveBeenCalledTimes(3);
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(hold.outcome).toBe('denied');
  });

  it('completes Cancel + Undo and failed-take retry in memory under Lockdown Mode (no indexedDB, no navigator.locks)', async () => {
    const originalMedia = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');
    const originalAudio = Object.getOwnPropertyDescriptor(globalThis, 'AudioContext');
    const originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks');
    const originalIdb = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');
    try {
      Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: undefined });
      Object.defineProperty(globalThis, 'AudioContext', { configurable: true, value: undefined });
      Object.defineProperty(navigator, 'locks', { configurable: true, value: undefined });
      Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: undefined });

      native.capture.mockReturnValue(true);
      native.canRequestPermission.mockReturnValue(true);
      native.permission.mockResolvedValue('granted');

      // 1) Hold, speak, slide to Cancel (80+ px up from default y=200), then Undo within 5 s and send.
      const el = await mount();
      await holdFor(el);
      await speak('cancel and undo');
      await elapse(1_000);
      move(el, 100);
      up(el, 100);
      await flush();
      expect(hold.outcome).toBe('cancelled');
      expect(hold.canUndoCancel).toBe(true);
      act(() => hold.undoCancel());
      await act(async () => pipeline.takes[0].resolve('taken back under lockdown'));
      await flush();
      expect(hold.phase).toBe('editing');
      expect(hold.editText).toBe('taken back under lockdown');
      act(() => hold.sendEdited());
      await flush();
      expect(send).toHaveBeenCalledWith('taken back under lockdown', expect.anything());

      // 2) A take whose transcription fails stays retryable in memory even without indexedDB/locks.
      await holdFor(el);
      await elapse(1_000);
      const failedTake = pipeline.takes[1];
      up(el, 720);
      await act(async () => failedTake.reject(new VoiceTranscriptionError('unavailable')));
      await flush();
      expect(hold.canRetry).toBe(true);
      await act(async () => { await hold.retry(); });
      await flush();
      expect(send).toHaveBeenCalledWith('heard again', expect.anything());
    } finally {
      if (originalMedia) Object.defineProperty(navigator, 'mediaDevices', originalMedia);
      if (originalAudio) Object.defineProperty(globalThis, 'AudioContext', originalAudio);
      else Reflect.deleteProperty(globalThis, 'AudioContext');
      if (originalLocks) Object.defineProperty(navigator, 'locks', originalLocks);
      else Reflect.deleteProperty(navigator, 'locks');
      if (originalIdb) Object.defineProperty(globalThis, 'indexedDB', originalIdb);
      else Reflect.deleteProperty(globalThis, 'indexedDB');
    }
  });

  it('forwards weakConnection, suppresses post-release preview updates, preserves gesture routing (Scheme A), and keeps Cancel+Undo intact', async () => {
    const onEdit = vi.fn();
    const el = await mount({ onEdit });

    // 1) Hold-to-send under weak connection still sends on release and ignores late preview trickles.
    await holdFor(el);
    expect(hold.weakConnection).toBe(false);
    await act(async () => { pipeline.takes[0].input.onWeakConnection?.(true); });
    expect(hold.weakConnection).toBe(true);
    await elapse(1_000);
    up(el);
    expect(hold.phase).toBe('settling');
    await act(async () => { pipeline.takes[0].input.onPreviewParts?.({ text: '滞后文字', stash: '' }); });
    expect(hold.text).toBe('');
    await act(async () => pipeline.takes[0].resolve('整段普通听写结果'));
    await flush();
    expect(send).toHaveBeenCalledExactlyOnceWith('整段普通听写结果', expect.anything());
    expect(onEdit).not.toHaveBeenCalled();
    expect(hold.weakConnection).toBe(false);

    // 2) Slide-to-Cancel + Undo under weak connection works identically and returns words to Edit.
    await holdFor(el);
    pipeline.takes[1].isSilent.mockReturnValue(false);
    await act(async () => { pipeline.takes[1].input.onWeakConnection?.(true); });
    expect(hold.weakConnection).toBe(true);
    await elapse(1_100);
    move(el, 100);
    up(el, 100);
    await flush();
    expect(hold.outcome).toBe('cancelled');
    expect(hold.canUndoCancel).toBe(true);
    expect(hold.weakConnection).toBe(false);
    act(() => hold.undoCancel());
    await act(async () => pipeline.takes[1].resolve('撤销恢复的整段文字'));
    await flush();
    expect(onEdit).toHaveBeenCalledExactlyOnceWith('撤销恢复的整段文字');
  });

  it('streams tidied stretches in place on long takes (>= minChars) with muted raw tail, keeps short takes and older servers unchanged, and preserves × set-aside cancel', async () => {
    const el = await mount({});
    const longSpoken =
      '嗯，那个令牌刷新那条啊，我想了一下还是先修吧，修完以后跑一遍回归，不要只跑冒烟，有问题直接找产品经理，不用等我。另外还有几件事，第一个是登录页那个第三方脚本，换之前先把影响范围列给我。';

    try {
      // 1) Long take on streaming-capable server: release turns spoken light (text='', stash=spoken),
      //    preserves trailing paragraph newlines & English spaces at the moving seam, and flips
      //    the final stretch to normal ink while the send POST is still in flight.
      let resolvePost!: (ok: boolean) => void;
      send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { resolvePost = resolve; }));
      pipeline.streamCleanupMinChars = 90;
      await holdFor(el);
      await act(async () => {
        pipeline.takes[0].input.onPreviewParts?.({ text: longSpoken.slice(0, -6), stash: longSpoken.slice(-6) });
      });
      await elapse(1_000);
      up(el);
      expect(hold.phase).toBe('settling');
      expect(hold.streamingTidy).toBe(true);
      expect(hold.text).toBe('');
      expect(hold.stash).toBe(longSpoken);

      await act(async () => {
        pipeline.takes[0].input.onCleanupProgress?.({
          text: '另外四件事：\n\n',
          rest: '第一个是登录页那个第三方脚本。',
          spokenEnd: 60,
        });
      });
      expect(hold.text).toBe('另外四件事：\n\n');
      expect(hold.stash).toBe('第一个是登录页那个第三方脚本。');

      await act(async () => {
        pipeline.takes[0].input.onCleanupProgress?.({
          text: 'First part, ',
          rest: 'second part still spoken.',
          spokenEnd: 70,
        });
      });
      expect(hold.text).toBe('First part, ');
      expect(hold.stash).toBe('second part still spoken.');

      await act(async () => pipeline.takes[0].resolve('令牌刷新那条先修，完整整理稿。'));
      await flush();
      // While the send POST is still pending, all final words are in normal ink and stash is empty.
      expect(hold.phase).toBe('settling');
      expect(hold.streamingTidy).toBe(true);
      expect(hold.text).toBe('令牌刷新那条先修，完整整理稿。');
      expect(hold.stash).toBe('');
      expect(send).toHaveBeenCalledWith('令牌刷新那条先修，完整整理稿。', expect.anything());
      await act(async () => { resolvePost(true); });
      await flush();
      expect(hold.streamingTidy).toBe(false);

      // 2) Short take (< 90 chars) on streaming-capable server: stays in normal ink (stash=''), streamingTidy=false, ignores stray progress.
      send.mockClear();
      await holdFor(el);
      await act(async () => {
        pipeline.takes[1].input.onPreviewParts?.({ text: '嗯回归跑完了', stash: '告诉我一声' });
      });
      await elapse(1_000);
      up(el);
      expect(hold.phase).toBe('settling');
      expect(hold.streamingTidy).toBe(false);
      expect(hold.text).toBe('嗯回归跑完了告诉我一声');
      expect(hold.stash).toBe('');
      await act(async () => {
        pipeline.takes[1].input.onCleanupProgress?.({ text: 'stray', rest: 'raw', spokenEnd: 2 });
      });
      expect(hold.text).toBe('嗯回归跑完了告诉我一声');
      expect(hold.stash).toBe('');
      await act(async () => pipeline.takes[1].resolve('回归跑完了告诉我一声。'));
      await flush();
      expect(send).toHaveBeenCalledExactlyOnceWith('回归跑完了告诉我一声。', expect.anything());

      // 3) Long take on OLD server (streamCleanupMinChars === null): stays in normal ink, streamingTidy=false.
      send.mockClear();
      pipeline.streamCleanupMinChars = null;
      await holdFor(el);
      await act(async () => {
        pipeline.takes[2].input.onPreviewParts?.({ text: longSpoken, stash: '' });
      });
      await elapse(1_000);
      up(el);
      expect(hold.phase).toBe('settling');
      expect(hold.streamingTidy).toBe(false);
      expect(hold.text).toBe(longSpoken);
      expect(hold.stash).toBe('');
      await act(async () => pipeline.takes[2].resolve('旧服务整理稿。'));
      await flush();
      expect(send).toHaveBeenCalledExactlyOnceWith('旧服务整理稿。', expect.anything());

      // 4) Cancel (×) during streaming-settling: sends nothing and keeps take via setAside.
      send.mockClear();
      pipeline.streamCleanupMinChars = 90;
      await holdFor(el);
      await act(async () => {
        pipeline.takes[3].input.onPreviewParts?.({ text: longSpoken, stash: '' });
      });
      await elapse(1_000);
      up(el);
      expect(hold.phase).toBe('settling');
      expect(hold.streamingTidy).toBe(true);
      expect(hold.text).toBe('');
      expect(hold.stash).toBe(longSpoken);
      await act(async () => { hold.cancelSettling?.(); });
      await flush();
      expect(pipeline.takes[3].setAside).toHaveBeenCalledOnce();
      expect(hold.streamingTidy).toBe(false);
      expect(send).not.toHaveBeenCalled();

      // 5) Resumed locked Cancel+Undo take with Latin prefix keeps the word space before muted spoken words on release,
      //    and preserves trailing punctuation space as tidied stretches arrive.
      send.mockClear();
      const longLatin =
        'and then please verify every single regression check across desktop and mobile before shipping the update.';
      await act(async () => { await hold.startLocked(); });
      await flush();
      await elapse(10);
      pipeline.takes[4].isSilent.mockReturnValue(false);
      await act(async () => {
        pipeline.takes[4].input.onPreviewParts?.({ text: 'hello there', stash: '' });
      });
      await elapse(1_000);
      act(() => hold.cancelLocked());
      await flush();
      expect(hold.canUndoCancel).toBe(true);
      await act(async () => { hold.undoCancel(); });
      await flush();
      await elapse(10);
      await act(async () => {
        pipeline.takes[5].input.onPreviewParts?.({ text: longLatin, stash: '' });
      });
      await elapse(1_000);
      act(() => hold.sendLocked());
      expect(hold.phase).toBe('settling');
      expect(hold.streamingTidy).toBe(true);
      expect(hold.text).toBe('hello there ');
      expect(hold.stash).toBe(longLatin);
      await act(async () => {
        pipeline.takes[5].input.onCleanupProgress?.({
          text: 'and then, ',
          rest: 'please verify every single regression check.',
          spokenEnd: 9,
        });
      });
      expect(hold.text).toBe('hello there and then, ');
      expect(hold.stash).toBe('please verify every single regression check.');
      await act(async () => pipeline.takes[5].resolve('and then please verify.'));
      await flush();
      expect(send).toHaveBeenCalledExactlyOnceWith('hello there and then please verify.', expect.anything());
      expect(hold.streamingTidy).toBe(false);

      // 6) Mid-stream cleanup fallback (`cleanup: 'fallback'`): keeps untidied rest muted and card still
      //    during the POST instead of turning untidied words to dark ink, while posting complete finalWords.
      send.mockClear();
      let resolveFallbackPost!: (ok: boolean) => void;
      send.mockImplementationOnce(() => new Promise<boolean>((resolve) => { resolveFallbackPost = resolve; }));
      pipeline.cleanupOutcome = 'fallback';
      await holdFor(el);
      await act(async () => {
        pipeline.takes[6].input.onPreviewParts?.({ text: longSpoken, stash: '' });
      });
      await elapse(1_000);
      up(el);
      await act(async () => {
        pipeline.takes[6].input.onCleanupProgress?.({
          text: '令牌刷新先修。',
          rest: longSpoken.slice(24),
          spokenEnd: 24,
        });
      });
      await act(async () => pipeline.takes[6].resolve(`令牌刷新先修。${longSpoken.slice(24)}`));
      await flush();
      // While POST is in flight on fallback, the untidied rest stays muted in stash and text stays at the tidied prefix.
      expect(hold.phase).toBe('settling');
      expect(hold.text).toBe('令牌刷新先修。');
      expect(hold.stash).toBe(longSpoken.slice(24));
      expect(send).toHaveBeenCalledExactlyOnceWith(`令牌刷新先修。${longSpoken.slice(24)}`, expect.anything());
      await act(async () => { resolveFallbackPost(true); });
      await flush();
      expect(hold.phase).toBe('idle');
    } finally {
      pipeline.streamCleanupMinChars = null;
      pipeline.cleanupOutcome = null;
    }
  });

  it('exits settling cleanly to interrupted with retry when transcription is cancelled or sending fails', async () => {
    // 1. Transcription rejects with cancelled while settling: must leave settling for interrupted/failed (never stuck).
    const el = await mount();
    await holdFor(el);
    await elapse(1_000);
    up(el);
    expect(hold.phase).toBe('settling');

    await act(async () => pipeline.takes[0].reject(new VoiceTranscriptionError('cancelled')));
    await flush();

    expect(hold.phase).toBe('interrupted');
    expect(hold.interruptReason).toBe('failed');
    expect(hold.canRetry).toBe(true);

    // 2. Sending fails after transcription while settling: also exits settling cleanly.
    cleanup();
    const failingSend = vi.fn().mockRejectedValue(new Error('send_unavailable'));
    const el2 = await mount({ send: failingSend });
    await holdFor(el2);
    await elapse(1_000);
    up(el2);
    expect(hold.phase).toBe('settling');

    await act(async () => pipeline.takes[1].resolve('spoken words to send'));
    await flush();

    expect(hold.phase).toBe('interrupted');
    expect(hold.text).toBe('spoken words to send');
    expect(failingSend).toHaveBeenCalledTimes(1);
  });
});
