/** @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { noteAppVoice } from './appVoice';
import { DESKTOP_VOICE_EVENT } from './desktopVoiceCapture';
import { nativeCaptureEndedError, nativeCaptureEndReason } from './nativeCaptureEnd';
import {
  adoptedCaptureFactory,
  desktopAdoptedCaptureFactory,
  emptyVoiceStream,
  ensureNativeCapturePermission,
  isNativeHoldGone,
  NATIVE_CAPTURE_SAMPLE_RATE,
  NATIVE_HOLD_GONE,
  NativePcmCapture,
  nativeCaptureFactory,
} from './nativeVoiceCapture';
import {
  SYSTEM_DEFAULT_VOICE_INPUT,
  VOICE_INPUT_FALLBACK_EVENT,
  writeVoiceInputSelection,
} from './voiceInput';
import { VoiceTranscriptionError } from './voiceRuntimeCore';
import { VoiceCaptureTrace } from './voiceCaptureTrace';
import { VoiceRecordingPipeline } from './voiceRecording';
import { ShowPageVoiceDictation } from './showPageVoiceDictation';

// A take the iOS App records (ios/Avibe/NativeHoldCapture.swift), against a stand-in bridge:
// its PCM reaches the pipeline as the page's own capture's does, and its end is the take's.

type Detail = { take: string; pcm?: string; ended?: boolean; reason?: string };

let listeners: ((detail: Detail) => void)[] = [];
/** What listens to the App's word about a hold it recognised (`voice.hold`). */
let holdListeners: ((detail: Record<string, unknown>) => void)[] = [];
let call: ReturnType<typeof vi.fn>;
let startAnswer: () => Promise<unknown>;
let adoptAnswer: () => Promise<unknown>;
let permission: string;

const install = (
  capabilities: Record<string, number> = { voice: 1, voiceCapture: 1, voiceHold: 2 },
  platform: 'ios' | 'android' = 'ios',
) => {
  listeners = [];
  holdListeners = [];
  call = vi.fn(async (method: string) => {
    if (method === 'voice.captureStart') return startAnswer();
    if (method === 'voice.holdAdopt') return adoptAnswer();
    if (method === 'voice.permission') return { state: permission };
    return null;
  });
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform,
      shellVersion: '1.0 (1)',
      capabilities,
      call,
      on: (event: string, handler: (detail: Detail) => void) => {
        if (event === 'voice.hold') {
          const hold = handler as unknown as (detail: Record<string, unknown>) => void;
          holdListeners.push(hold);
          return () => {
            holdListeners = holdListeners.filter((listener) => listener !== hold);
          };
        }
        expect(event).toBe('voice.capture');
        listeners.push(handler);
        return () => {
          listeners = listeners.filter((listener) => listener !== handler);
        };
      },
    },
  });
};

const takeId = () => {
  const start = call.mock.calls.find(([method]) => method === 'voice.captureStart');
  if (!start) throw new Error('no take started');
  return (start[1] as { take: string }).take;
};
const emit = (detail: Partial<Detail>) => {
  for (const listener of [...listeners]) listener({ take: takeId(), ...detail });
};
const pcm = (samples: number[]) => {
  const bytes = new Uint8Array(new Int16Array(samples).buffer);
  return btoa(String.fromCharCode(...bytes));
};

const handlers = () => ({
  onSamples: vi.fn(),
  onLevel: vi.fn(),
  onAudio: vi.fn(),
  onCaptureState: vi.fn(),
  onStopped: vi.fn(),
  onError: vi.fn(),
});

beforeEach(() => {
  install();
  startAnswer = async () => ({ sampleRate: 16_000, activateMs: 40, engineMs: 30 });
  adoptAnswer = async () => ({ sampleRate: 16_000, timings: {} });
  permission = 'granted';
});
afterEach(() => {
  delete (window as { avibeNative?: unknown }).avibeNative;
  vi.useRealTimers();
});

describe('NativePcmCapture', () => {
  it("hands the pipeline the App's PCM and loudness, and stops when the App says it is done", async () => {
    const trace = new VoiceCaptureTrace('hold', 'take-1');
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000, trace);
    await capture.start();

    expect(call).toHaveBeenCalledWith('voice.captureStart', { take: expect.stringMatching(/^[a-z0-9]{2,64}$/) });
    expect(on.onCaptureState).toHaveBeenCalledWith('live');
    // One loudness reading per 32 ms (512 samples), as the page's own capture gives them.
    emit({ pcm: pcm([...new Array(512).fill(16_384), -1, 32_767, -32_768]) });
    const [samples] = on.onSamples.mock.calls[0];
    expect(Array.from(samples.slice(510))).toEqual([16_384, 16_384, -1, 32_767, -32_768]);
    expect(on.onLevel).toHaveBeenCalledTimes(1);
    expect(on.onLevel.mock.calls[0][0]).toBeCloseTo(0.5, 5);
    // Another take's audio is not this one's.
    for (const listener of listeners) listener({ take: 'someone-else', pcm: pcm([1, 2]) });
    expect(on.onSamples).toHaveBeenCalledTimes(1);

    capture.stop();
    expect(call).toHaveBeenCalledWith('voice.captureStop', { take: takeId() });
    // What the App still held comes before its end.
    emit({ pcm: pcm([7, 8]) });
    expect(on.onStopped).not.toHaveBeenCalled();
    emit({ ended: true });
    expect(on.onSamples).toHaveBeenCalledTimes(2);
    expect(on.onStopped).toHaveBeenCalledTimes(1);
    expect(on.onError).not.toHaveBeenCalled();
    expect(listeners).toHaveLength(0);

    const attempt = trace.toEvent('sent').attempts[0];
    expect(attempt).toMatchObject({ kind: 'native', mic: 'ok', sampleRate: 16_000, chunks: 2, levels: 1, end: 'rendered' });
    expect(attempt.firstFrameMs).toBeGreaterThanOrEqual(0);
    // The App's own two steps of the start it was asked for: where a slow start went.
    expect(attempt).toMatchObject({ holdActMs: 40, holdStartMs: 30 });
    expect(attempt.hold).toBeUndefined();
  });

  it('takes a hold the App recognised itself: its take, its audio since touch-down, its timings', async () => {
    const trace = new VoiceCaptureTrace('hold', 'take-1');
    const on = handlers();
    adoptAnswer = async () => ({
      sampleRate: 16_000,
      timings: { variant: 'early', route: 'Speaker', recognisedAt: 200, hapticAt: 200, liveAt: 61, firstBufferAt: 160, adoptedAt: 231, activateMs: 38, startMs: 21, cueToLive: -139 },
    });
    const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
    const starting = capture.start();
    // Its audio can come before the answer: listened for first.
    expect(listeners).toHaveLength(1);
    await starting;

    // Taken, never started: the App has had the microphone open since the finger came down.
    expect(call).toHaveBeenCalledWith('voice.holdAdopt', { take: 'n0123456789abcdef' });
    expect(call.mock.calls.some(([method]) => method === 'voice.captureStart')).toBe(false);
    expect(on.onCaptureState).toHaveBeenCalledWith('live');
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', pcm: pcm([5, 6, 7]) });
    expect(Array.from(on.onSamples.mock.calls[0][0])).toEqual([5, 6, 7]);

    capture.stop();
    expect(call).toHaveBeenCalledWith('voice.captureStop', { take: 'n0123456789abcdef' });
    // The App's last word on the hold comes before the take's end; another take's is not this one's.
    for (const listener of [...holdListeners]) listener({ phase: 'timings', take: 'someone-else', timings: { releasedAt: 1 } });
    for (const listener of [...holdListeners]) {
      listener({ phase: 'timings', take: 'n0123456789abcdef', timings: { variant: 'early', recognisedAt: 200, liveAt: 61, firstBufferAt: 160, adoptedAt: 231, releasedAt: 2_480, end: 'stopped' } });
    }
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
    expect(on.onStopped).toHaveBeenCalledTimes(1);
    expect(listeners).toHaveLength(0);
    expect(holdListeners).toHaveLength(0);

    // Numbers, the variant, and fixed-set route/why only: nothing else of what the App said is kept.
    const attempt = trace.toEvent('sent').attempts[0];
    expect(attempt).toMatchObject({
      kind: 'native', mic: 'ok', end: 'rendered',
      hold: 'early', holdRoute: 'Speaker', holdRecMs: 200, holdLiveMs: 61, holdBufMs: 160, holdAdoptMs: 231, holdUpMs: 2_480, holdActMs: 38, holdStartMs: 21,
    });
    expect(Object.keys(attempt).filter((key) => key.startsWith('hold')).sort()).toEqual(
      ['hold', 'holdActMs', 'holdAdoptMs', 'holdBufMs', 'holdLiveMs', 'holdRecMs', 'holdRoute', 'holdStartMs', 'holdUpMs'],
    );
  });

  it('keeps the App\'s hold why and output route from fixed sets, maps unknown values to unknown, and omits absent fields', async () => {
    const runWithTimings = async (timings: Record<string, unknown>) => {
      const on = handlers();
      const trace = new VoiceCaptureTrace('hold', 'dictation-why');
      adoptAnswer = async () => ({ sampleRate: 16_000, timings });
      const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
      await capture.start();
      const attempt = trace.toEvent('sent').attempts[0];
      capture.stop();
      for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
      return attempt;
    };

    const otherAudio = await runWithTimings({ variant: 'late', why: 'other', route: 'Speaker' });
    expect(otherAudio).toMatchObject({ hold: 'late', holdWhy: 'other', holdRoute: 'Speaker' });

    const bluetooth = await runWithTimings({ variant: 'late', why: 'bluetooth', route: 'BluetoothA2DPOutput' });
    expect(bluetooth).toMatchObject({ hold: 'late', holdWhy: 'bluetooth', holdRoute: 'BluetoothA2DPOutput' });

    const noOutput = await runWithTimings({ variant: 'early', route: 'none' });
    expect(noOutput).toMatchObject({ hold: 'early', holdRoute: 'none' });
    expect('holdWhy' in noOutput).toBe(false);

    const unknownValues = await runWithTimings({ variant: 'late', why: 'call_audio', route: 'Owner AirPods Pro' });
    expect(unknownValues).toMatchObject({ hold: 'late', holdWhy: 'unknown', holdRoute: 'unknown' });

    const neither = await runWithTimings({ variant: 'early' });
    expect(neither.hold).toBe('early');
    expect('holdWhy' in neither).toBe(false);
    expect('holdRoute' in neither).toBe(false);

    const emptyAndNonString = await runWithTimings({ variant: 'early', why: 123, route: '' });
    expect('holdWhy' in emptyAndNonString).toBe(false);
    expect('holdRoute' in emptyAndNonString).toBe(false);
  });

  // From TestFlight 52.1: when the microphone could start, and the App's counts of the touches
  // that were not holds, which the App's last word on a hold carries (`taps`).
  it('keeps when the App\'s microphone could start and its counts of the touches that were not holds', async () => {
    const on = handlers();
    const trace = new VoiceCaptureTrace('hold', 'dictation-2');
    adoptAnswer = async () => ({ sampleRate: 16_000, timings: { variant: 'early', startAfterMs: 50, deliveryMs: 14 } });
    const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
    await capture.start();
    capture.stop();
    for (const listener of [...holdListeners]) {
      listener({
        phase: 'timings',
        take: 'n0123456789abcdef',
        timings: {
          variant: 'early', startAfterMs: 50, deliveryMs: 14, armedAt: 66, beginAt: 66, categoryMs: 9, prepareMs: 28,
          taps: '50:3 75:12 100:4 moved=2 open=1 w50=9 w80=4',
          tapsLost: 'lost=3 c50=0 c80=1 c100=2 c120=3',
        },
      });
    }
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
    const attempt = trace.toEvent('sent').attempts[0];
    expect(attempt).toMatchObject({
      holdT: 50, holdDlyMs: 14, holdArmMs: 66, holdBeginMs: 66, holdCatMs: 9, holdPrepMs: 28,
      holdTaps: 19, holdTapsMoved: 2, holdTapsOpen: 1, holdTapsW50: 9, holdTapsW80: 4, holdTapsW100: 0, holdTapsW120: 0,
      holdTapsLost: 3, holdTapsC50: 0, holdTapsC80: 1, holdTapsC100: 2, holdTapsC120: 3,
    });
  });

  it('keeps how the App\'s engine was started again after its configuration changed', async () => {
    const on = handlers();
    const trace = new VoiceCaptureTrace('hold', 'dictation-5');
    adoptAnswer = async () => ({ sampleRate: 16_000, timings: { variant: 'early' } });
    const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
    await capture.start();
    capture.stop();
    for (const listener of [...holdListeners]) {
      listener({
        phase: 'timings',
        take: 'n0123456789abcdef',
        timings: {
          variant: 'early', restarts: 1, cfgAt: 612,
          cfgFrom: 'MicrophoneBuiltIn', cfgFromHz: 48_000, cfgFromCh: 1,
          cfgTo: 'AirPodsMicrophone', cfgToHz: 24_000, cfgToCh: 1,
          cueMs: 245,
          inputPort: 'bluetooth',
          cueSource: 'bluetooth_zeros',
          interruptReason: 'route_disconnected',
          interruptRestart: 'helped',
          haptics: 'refused',
          cuePeakDbfs: -18,
        },
      });
    }
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
    const attempt = trace.toEvent('sent').attempts[0];
    expect(attempt).toMatchObject({
      holdRestarts: 1,
      holdCfgMs: 612,
      holdCfgFrom: 'MicrophoneBuiltIn', holdCfgFromHz: 48_000, holdCfgFromCh: 1,
      // A port the trace does not name is `other`.
      holdCfgTo: 'other', holdCfgToHz: 24_000, holdCfgToCh: 1,
      cueMs: 245,
      holdInput: 'bluetooth',
      holdCueSource: 'bluetooth_zeros',
      holdInterruptReason: 'route_disconnected',
      holdInterruptRestart: 'helped',
      holdHaptics: 'refused',
      holdCuePeakDbfs: -18,
    });
  });

  it('drops out-of-range or unknown interruption, haptics, and post-cue peak fields and passes start haptics', async () => {
    const on = handlers();
    const trace = new VoiceCaptureTrace('hold', 'dictation-closed');
    adoptAnswer = async () => ({
      sampleRate: 16_000,
      timings: {
        variant: 'late',
        cueMs: -1,
        cfgAt: 12.5,
        inputPort: 'Owner AirPods Pro',
        cueSource: 'timeout',
        interruptReason: 'free text from phone',
        interruptRestart: 'maybe',
        haptics: 'muted_by_user',
        cuePeakDbfs: 1,
      },
    });
    const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
    await capture.start();
    const attempt = trace.toEvent('sent').attempts[0];
    expect(attempt.cueMs).toBeUndefined();
    expect(attempt.holdCfgMs).toBeUndefined();
    expect(attempt.holdInput).toBeUndefined();
    expect(attempt.holdCueSource).toBeUndefined();
    expect(attempt.holdInterruptReason).toBeUndefined();
    expect(attempt.holdInterruptRestart).toBeUndefined();
    expect(attempt.holdHaptics).toBeUndefined();
    expect(attempt.holdCuePeakDbfs).toBeUndefined();
    capture.stop();
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });

    // Second start path (`voice.captureStart`) also forwards `haptics` and `inputPort`.
    const startTrace = new VoiceCaptureTrace('hold', 'dictation-start-haptics');
    startAnswer = async () => ({
      sampleRate: 16_000, activateMs: 20, engineMs: 15, haptics: 'failed', inputPort: 'built_in',
    });
    const startCapture = new NativePcmCapture(handlers(), 5_000, startTrace);
    await startCapture.start();
    expect(startTrace.toEvent('sent').attempts[0]).toMatchObject({
      holdHaptics: 'failed',
      holdInput: 'built_in',
    });
    startCapture.stop();
    emit({ ended: true });
  });

  it('keeps none of the counts of taps of unknown length when the App\'s line is not what it writes', async () => {
    for (const tapsLost of ['lost=3', 'lost=3 c50=0 c80=1 c100=2 c120=3 secret=1', 'c50=0 c80=1 c100=2 c120=3', 3]) {
      const on = handlers();
      const trace = new VoiceCaptureTrace('hold', 'dictation-4');
      adoptAnswer = async () => ({ sampleRate: 16_000, timings: { variant: 'early', taps: '50:3', tapsLost } });
      const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
      await capture.start();
      const attempt = trace.toEvent('sent').attempts[0];
      expect(attempt.holdTaps, String(tapsLost)).toBe(3);
      expect(Object.keys(attempt).filter((key) => key === 'holdTapsLost' || key.startsWith('holdTapsC')), String(tapsLost)).toEqual([]);
      capture.stop();
      for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
    }
  });

  it('keeps none of the tap counts when the App\'s line is not what it writes', async () => {
    for (const taps of ['50:3 secret=1', '50:3  75:1', 'hold taps 50:3', 42, 'x'.repeat(401)]) {
      const on = handlers();
      const trace = new VoiceCaptureTrace('hold', 'dictation-3');
      adoptAnswer = async () => ({ sampleRate: 16_000, timings: { variant: 'early', taps } });
      const capture = adoptedCaptureFactory('n0123456789abcdef')(emptyVoiceStream(), 16_000, 0, on, 5_000, trace) as NativePcmCapture;
      await capture.start();
      const attempt = trace.toEvent('sent').attempts[0];
      expect(Object.keys(attempt).filter((key) => key.startsWith('holdTaps')), String(taps)).toEqual([]);
      capture.stop();
      for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
    }
  });

  it('hands on what was recorded before the take was taken 100 ms at a time, in order', async () => {
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000, undefined, 'n0123456789abcdef');
    await capture.start();
    // 1.2 s since touch-down, in the one event the App sends first: live recognition takes
    // frames, not one of any size.
    const since = Array.from({ length: 19_200 }, (_, index) => index % 30_000);
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', pcm: pcm(since) });
    expect(on.onSamples).toHaveBeenCalledTimes(12);
    const handed = on.onSamples.mock.calls.flatMap(([samples]) => Array.from(samples as Int16Array));
    expect(on.onSamples.mock.calls.every(([samples]) => (samples as Int16Array).length === 1_600)).toBe(true);
    expect(handed).toEqual(since);
    capture.stop();
    for (const listener of [...listeners]) listener({ take: 'n0123456789abcdef', ended: true });
  });

  it('says so when the App no longer has the take it was to take', async () => {
    const trace = new VoiceCaptureTrace('hold');
    const on = handlers();
    adoptAnswer = async () => {
      throw { code: 'failed', message: 'gone' };
    };
    const capture = new NativePcmCapture(on, 5_000, trace, 'n0123456789abcdef');
    const failure = await capture.start().then(() => null, (error: unknown) => error);
    expect(isNativeHoldGone(failure)).toBe(true);
    expect(isNativeHoldGone(new Error('other'))).toBe(false);
    expect(on.onCaptureState).not.toHaveBeenCalled();
    expect(listeners).toHaveLength(0);
    expect(holdListeners).toHaveLength(0);
    expect(trace.toEvent('failed').attempts[0]).toMatchObject({ kind: 'native', end: 'error' });
  });

  it('records through the App only where it can and its microphone is allowed', async () => {
    expect(await ensureNativeCapturePermission()).toBe(true);
    // Without `voicePermissionRequest`, the first answer to the microphone question is WebKit's.
    permission = 'prompt';
    expect(await ensureNativeCapturePermission()).toBe(false);
    permission = 'denied';
    expect(await ensureNativeCapturePermission()).toBe(false);
    permission = 'granted';
    install({ voice: 1 });
    expect(await ensureNativeCapturePermission()).toBe(false);
    delete (window as { avibeNative?: unknown }).avibeNative;
    expect(await ensureNativeCapturePermission()).toBe(false);

    // The instance's off switch: tap and Show Page takes are the page's again.
    install();
    try {
      noteAppVoice({ app_hold: false });
      expect(await ensureNativeCapturePermission()).toBe(false);
    } finally {
      noteAppVoice({ app_hold: true });
    }
    expect(await ensureNativeCapturePermission()).toBe(true);
  });

  it('routes Android’s first take to captureStart for the native permission prompt', async () => {
    permission = 'prompt';
    install({ voice: 1, voiceCapture: 1 }, 'android');
    expect(await ensureNativeCapturePermission()).toBe(true);
    expect(call).not.toHaveBeenCalled();
    install({ voice: 1 }, 'android');
    expect(await ensureNativeCapturePermission()).toBe(false);
  });

  it('reports a take the App ended on its own as a capture failure, keeping what came', async () => {
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000);
    await capture.start();
    emit({ pcm: pcm([1, 2, 3]) });
    emit({ ended: true, reason: 'interrupted' });
    expect(on.onSamples).toHaveBeenCalledTimes(1);
    expect(on.onError).toHaveBeenCalledWith(new Error('native voice capture ended: interrupted'));
    expect(nativeCaptureEndReason(on.onError.mock.calls[0][0])).toBe('interrupted');
    expect(nativeCaptureEndReason(nativeCaptureEndedError('route'))).toBe('route');
    expect(nativeCaptureEndReason(new Error('other'))).toBeNull();
    expect(on.onStopped).toHaveBeenCalledTimes(1);
    expect(on.onError.mock.invocationCallOrder[0]).toBeLessThan(on.onStopped.mock.invocationCallOrder[0]);
  });

  it('records why the App ended a take, apart from a release', async () => {
    const trace = new VoiceCaptureTrace('hold');
    const capture = new NativePcmCapture(handlers(), 5_000, trace);
    await capture.start();
    emit({ pcm: pcm([1, 2, 3]) });
    emit({ ended: true, reason: 'route' });
    expect(trace.toEvent('interrupted').attempts[0]).toMatchObject({ kind: 'native', end: 'error', nativeEnd: 'route' });

    const other = new VoiceCaptureTrace('hold');
    install();
    const second = new NativePcmCapture(handlers(), 5_000, other);
    await second.start();
    emit({ ended: true, reason: 'something new' });
    expect(other.toEvent('interrupted').attempts[0]).toMatchObject({ end: 'error', nativeEnd: 'other' });
  });

  it('paces the loudness of a 100 ms chunk out one reading per 32 ms, not in a burst', async () => {
    vi.useFakeTimers();
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000);
    await capture.start();
    emit({ pcm: pcm(new Array(1_600).fill(8_192)) });
    expect(on.onLevel).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(31);
    expect(on.onLevel).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1);
    expect(on.onLevel).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(32);
    expect(on.onLevel).toHaveBeenCalledTimes(3);
    vi.advanceTimersByTime(320);
    expect(on.onLevel).toHaveBeenCalledTimes(3);
    // None is left to come after the take.
    emit({ pcm: pcm(new Array(1_600).fill(8_192)) });
    capture.stop();
    emit({ ended: true });
    const after = on.onLevel.mock.calls.length;
    vi.advanceTimersByTime(320);
    expect(on.onLevel).toHaveBeenCalledTimes(after);
  });

  it('ends on its own when the App never answers the stop', async () => {
    vi.useFakeTimers();
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000);
    await capture.start();
    capture.stop();
    vi.advanceTimersByTime(4_999);
    expect(on.onStopped).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(on.onStopped).toHaveBeenCalledTimes(1);
  });

  it('keeps its readings level with the audio when its timers fire late', async () => {
    vi.useFakeTimers();
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000);
    await capture.start();
    // Three seconds of audio in 100 ms chunks (93.75 readings), each timer firing 3 ms late:
    // paced 35 ms apart they would fall ~10 readings (300 ms) behind.
    const realSetTimeout = globalThis.setTimeout;
    const late = vi.spyOn(globalThis, 'setTimeout').mockImplementation(((fn: () => void, ms?: number) => realSetTimeout(fn, (ms ?? 0) + 3)) as typeof setTimeout);
    for (let chunk = 0; chunk < 30; chunk += 1) {
      emit({ pcm: pcm(new Array(1_600).fill(8_192)) });
      vi.advanceTimersByTime(100);
    }
    late.mockRestore();
    // Paced against a deadline: what is still queued is at most about one chunk's worth.
    expect(on.onLevel.mock.calls.length).toBeGreaterThanOrEqual(90);
    capture.stop();
  });

  it('asks the App for nothing when its take was stopped before it began', async () => {
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000);
    capture.stop();
    await capture.start();
    expect(call).not.toHaveBeenCalled();
    expect(listeners).toHaveLength(0);
    expect(on.onStopped).toHaveBeenCalledTimes(1);
  });

  it("starts no App microphone for a take whose page was already hidden", async () => {
    const hidden = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    try {
      const pipeline = new VoiceRecordingPipeline({
        stream: { getTracks: () => [], getAudioTracks: () => [] } as unknown as MediaStream,
        segmentMs: 30_000,
        createCapture: nativeCaptureFactory,
        onSegment: () => undefined,
        onStopped: () => undefined,
      });
      expect(await pipeline.start()).toBe(false);
    } finally {
      hidden.mockRestore();
    }
    expect(call).not.toHaveBeenCalled();
    expect(listeners).toHaveLength(0);
  });

  it('names a refused start as the microphone errors the hold already explains', async () => {
    for (const [message, name] of [['permission', 'NotAllowedError'], ['busy', 'NotReadableError'], ['engine:-10868', 'other']]) {
      startAnswer = async () => {
        throw { code: 'failed', message };
      };
      const trace = new VoiceCaptureTrace('hold');
      const capture = new NativePcmCapture(handlers(), 5_000, trace);
      await expect(capture.start()).rejects.toMatchObject({ name });
      const event = trace.toEvent('failed');
      expect(event.attempts[0]).toMatchObject({ kind: 'native', mic: name, end: 'error' });
      // The take's own microphone answer is the App's: a refused start is no microphone.
      expect(event).toMatchObject({ mic: name, captureClass: 'no_microphone' });
      expect(event.micMs).toBeGreaterThanOrEqual(0);
      expect(listeners).toHaveLength(0);
    }
  });

  it('starts nothing more when the take was stopped while the App was starting', async () => {
    let answer!: (value: unknown) => void;
    startAnswer = () => new Promise((resolve) => {
      answer = resolve;
    });
    const on = handlers();
    const capture = new NativePcmCapture(on, 5_000);
    const started = capture.start();
    await Promise.resolve();
    capture.stop();
    answer({ sampleRate: 16_000 });
    await started;
    expect(on.onCaptureState).not.toHaveBeenCalled();
    expect(listeners).toHaveLength(1);
    expect(call.mock.calls.filter(([method]) => method === 'voice.captureStop')).toHaveLength(2);
    emit({ ended: true });
    expect(on.onStopped).toHaveBeenCalledTimes(1);
  });

  it('counts 300 ms of zeros as live audio on Bluetooth headsets, and never on built_in or missing inputPort (Ruling 8)', async () => {
    // 1) Bluetooth headset: 200 ms of zeros is not live yet; 300 ms (4,800 samples at 16 kHz) fires onAudio once.
    startAnswer = async () => ({ sampleRate: 16_000, inputPort: 'bluetooth' });
    const btOn = handlers();
    const btCapture = new NativePcmCapture(btOn, 5_000);
    await btCapture.start();
    emit({ pcm: pcm(new Array(1_600).fill(0)) });
    emit({ pcm: pcm(new Array(1_600).fill(0)) });
    expect(btOn.onAudio).not.toHaveBeenCalled();
    emit({ pcm: pcm(new Array(1_600).fill(0)) });
    expect(btOn.onAudio).toHaveBeenCalledTimes(1);
    emit({ pcm: pcm([100, 200]) });
    expect(btOn.onAudio).toHaveBeenCalledTimes(1);
    btCapture.stop();
    emit({ ended: true });

    // 2) Built-in microphone and missing inputPort (older App): zeros never fire onAudio; first non-zero sample does.
    for (const answer of [{ sampleRate: 16_000, inputPort: 'built_in' }, { sampleRate: 16_000 }]) {
      install();
      startAnswer = async () => answer;
      const on = handlers();
      const capture = new NativePcmCapture(on, 5_000);
      await capture.start();
      for (let i = 0; i < 10; i += 1) emit({ pcm: pcm(new Array(1_600).fill(0)) });
      expect(on.onAudio, JSON.stringify(answer)).not.toHaveBeenCalled();
      emit({ pcm: pcm([0, 0, 5, 0]) });
      expect(on.onAudio, JSON.stringify(answer)).toHaveBeenCalledTimes(1);
      capture.stop();
      emit({ ended: true });
    }
  });

  it('wires real NativePcmCapture + VoiceRecordingPipeline + ShowPageVoiceDictation onAudio for Bluetooth zeros before or after start reply', async () => {
    const runCase = async (port: string | undefined, early: boolean, adopt: boolean) => {
      install({ voice: 1, voiceCapture: 1, voiceHold: 4 });
      let answerStart!: () => void;
      const startGate = new Promise<void>((resolve) => { answerStart = resolve; });
      const reply = async () => {
        await startGate;
        return { sampleRate: 16_000, timings: {}, ...(port ? { inputPort: port } : {}) };
      };
      startAnswer = reply;
      adoptAnswer = reply;
      let audioCount = 0;
      const dictation = new ShowPageVoiceDictation(
        {
          before: '',
          after: '',
          entry: 'hold',
          nativeCapture: adopt ? { adopt: 'n1' } : true,
          onAudio: () => { audioCount += 1; },
        },
        {
          createRealtime: () => ({
            start: async () => undefined,
            sendPcm: () => true,
            finish: async () => ({ text: '', cleanup: 'success' as const }),
            abort: () => undefined,
          }),
          createQueue: () => ({ enqueue: async () => undefined }),
        },
      );
      void dictation.done.catch(() => undefined);
      const starting = dictation.start();
      await new Promise((resolve) => setTimeout(resolve, 5));
      const zeros100ms = pcm(new Array(1_600).fill(0));
      const emitZeros = () => {
        const id = adopt ? 'n1' : takeId();
        for (const listener of [...listeners]) listener({ take: id, pcm: zeros100ms });
      };
      if (early) {
        for (let i = 0; i < 4; i += 1) emitZeros();
      }
      const beforeReply = audioCount;
      answerStart();
      await starting;
      const atReply = audioCount;
      if (!early) {
        emitZeros();
        emitZeros();
      }
      const at200ms = audioCount;
      if (!early) emitZeros();
      emitZeros();
      emitZeros();
      const atEnd = audioCount;
      dictation.abort();
      return { beforeReply, atReply, at200ms, atEnd };
    };

    expect(await runCase('bluetooth', false, false)).toEqual({ beforeReply: 0, atReply: 0, at200ms: 0, atEnd: 1 });
    expect(await runCase('bluetooth', true, false)).toEqual({ beforeReply: 0, atReply: 1, at200ms: 1, atEnd: 1 });
    expect(await runCase('built_in', false, false)).toEqual({ beforeReply: 0, atReply: 0, at200ms: 0, atEnd: 0 });
    expect(await runCase(undefined, true, false)).toEqual({ beforeReply: 0, atReply: 0, at200ms: 0, atEnd: 0 });
    expect(await runCase('wired', false, false)).toEqual({ beforeReply: 0, atReply: 0, at200ms: 0, atEnd: 0 });
    expect(await runCase('bluetooth', false, true)).toEqual({ beforeReply: 0, atReply: 0, at200ms: 0, atEnd: 0 });
  });

  it("drives the take's pipeline: its segments are the App's audio", async () => {
    const segments: number[] = [];
    const stopped = vi.fn();
    const pipeline = new VoiceRecordingPipeline({
      stream: { getTracks: () => [], getAudioTracks: () => [] } as unknown as MediaStream,
      segmentMs: 30_000,
      createCapture: nativeCaptureFactory,
      onSegment: (_blob, metadata) => segments.push(metadata.durationMs),
      onStopped: stopped,
    });
    expect(await pipeline.start()).toBe(true);
    emit({ pcm: pcm(new Array(16_000).fill(1_000)) });
    pipeline.finish();
    emit({ ended: true });
    await vi.waitFor(() => expect(stopped).toHaveBeenCalled());
    expect(segments).toEqual([1_000]);
  });

  it('supports macOS Desktop direct start, deviceUid, fallback event, error mapping, and early adopt', async () => {
    delete (window as { avibeNative?: unknown }).avibeNative;
    const win = window as Window & {
      __AVIBE_DESKTOP_SHELL__?: true;
      __AVIBE_DESKTOP_VOICE__?: 1;
      __TAURI_INTERNALS__?: { invoke?: ReturnType<typeof vi.fn> };
    };
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'desktop_voice_permission') return { state: 'undetermined' };
      if (cmd === 'desktop_voice_start') {
        return { sampleRate: 16_000, engineMs: 25, firstBufferMs: 41, deviceFallback: true };
      }
      if (cmd === 'desktop_voice_adopt') {
        const take = String(args?.take ?? '');
        window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, {
          detail: { take, pcm: pcm([10, -10, 20, -20]) },
        }));
        return { sampleRate: 16_000, engineMs: 12, firstBufferMs: 30, bufferedBytes: 8, deviceFallback: true };
      }
      if (cmd === 'desktop_voice_stop') return null;
      return null;
    });
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__TAURI_INTERNALS__ = { invoke };

    const fallbacks = vi.fn();
    window.addEventListener(VOICE_INPUT_FALLBACK_EVENT, fallbacks);
    try {
      // macOS Desktop allows native capture even when TCC is undetermined (prompts in start).
      expect(await ensureNativeCapturePermission()).toBe(true);
      noteAppVoice({ app_hold: false });
      expect(await ensureNativeCapturePermission()).toBe(false);
      noteAppVoice({ app_hold: true });

      // Direct start forwards saved deviceUid and announces fallback.
      writeVoiceInputSelection('usb-mic-1');
      const directTrace = new VoiceCaptureTrace('hold');
      const directOn = handlers();
      const direct = new NativePcmCapture(directOn, 5_000, directTrace);
      await direct.start();
      expect(invoke).toHaveBeenCalledWith('desktop_voice_start', expect.objectContaining({
        deviceUid: 'usb-mic-1',
      }));
      expect(fallbacks).toHaveBeenCalledTimes(1);
      expect(directTrace.toEvent('sent').attempts[0]).toMatchObject({
        kind: 'native',
        holdStartMs: 25,
        holdBufMs: 41,
      });
      direct.stop();
      const directTake = String((invoke.mock.calls.find(([cmd]) => cmd === 'desktop_voice_start')?.[1] as { take?: string })?.take ?? '');
      window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: directTake, ended: true } }));
      expect(directOn.onStopped).toHaveBeenCalledTimes(1);

      // Early adopt calls desktop_voice_adopt and flushes buffered PCM into onSamples.
      const adoptTrace = new VoiceCaptureTrace('hold');
      const adoptOn = handlers();
      const adopted = desktopAdoptedCaptureFactory('d_early_1')(
        emptyVoiceStream(),
        NATIVE_CAPTURE_SAMPLE_RATE,
        16_000,
        adoptOn,
        5_000,
        adoptTrace,
      );
      await adopted.start();
      expect(invoke).toHaveBeenCalledWith('desktop_voice_adopt', { take: 'd_early_1' });
      expect(fallbacks).toHaveBeenCalledTimes(2);
      expect(adoptOn.onSamples).toHaveBeenCalledTimes(1);
      expect(Array.from(adoptOn.onSamples.mock.calls[0][0] as Int16Array)).toEqual([10, -10, 20, -20]);
      expect(adoptTrace.toEvent('sent').attempts[0]).toMatchObject({
        kind: 'native',
        hold: 'early',
        holdStartMs: 12,
        holdBufMs: 30,
      });
      adopted.stop();
      window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: 'd_early_1', ended: true } }));

      // Error mapping: locked -> cancelled, gone -> NATIVE_HOLD_GONE, permission -> NotAllowedError, busy -> NotReadableError.
      invoke.mockRejectedValueOnce('locked');
      await expect(new NativePcmCapture(handlers(), 5_000).start()).rejects.toMatchObject({
        name: 'VoiceTranscriptionError',
        code: 'cancelled',
      });
      expect(new VoiceTranscriptionError('cancelled').code).toBe('cancelled');

      invoke.mockRejectedValueOnce('gone');
      await expect(new NativePcmCapture(handlers(), 5_000, undefined, { desktopAdopt: 'd_gone' }).start()).rejects.toMatchObject({
        name: NATIVE_HOLD_GONE,
      });

      invoke.mockRejectedValueOnce('permission');
      await expect(new NativePcmCapture(handlers(), 5_000).start()).rejects.toMatchObject({
        name: 'NotAllowedError',
      });

      invoke.mockRejectedValueOnce('busy');
      await expect(new NativePcmCapture(handlers(), 5_000).start()).rejects.toMatchObject({
        name: 'NotReadableError',
      });

      invoke.mockRejectedValueOnce('no_device');
      await expect(new NativePcmCapture(handlers(), 5_000).start()).rejects.toMatchObject({
        name: 'NotFoundError',
      });

      // Invalid stored CoreAudio UID omits deviceUid instead of failing with invalid_device.
      window.localStorage.setItem('avibe.voiceInput.desktopDeviceUid', 'bad\nuid');
      invoke.mockClear();
      const safeCapture = new NativePcmCapture(handlers(), 5_000);
      await safeCapture.start();
      const startArgs = invoke.mock.calls.find(([cmd]) => cmd === 'desktop_voice_start')?.[1] as Record<string, unknown>;
      expect(startArgs).not.toHaveProperty('deviceUid');
      safeCapture.stop();
      window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: String(startArgs?.take ?? ''), ended: true } }));

      // Flipping app_hold to false mid-take must still reach desktop_voice_stop so the mic never leaks.
      invoke.mockClear();
      const midTakeOn = handlers();
      const midTake = new NativePcmCapture(midTakeOn, 5_000);
      await midTake.start();
      const midTakeId = String(
        (invoke.mock.calls.find(([cmd]) => cmd === 'desktop_voice_start')?.[1] as { take?: string })?.take ?? '',
      );
      expect(midTakeId).not.toBe('');
      noteAppVoice({ app_hold: false });
      midTake.stop();
      await Promise.resolve();
      expect(invoke).toHaveBeenCalledWith('desktop_voice_stop', { take: midTakeId });
      window.dispatchEvent(new CustomEvent(DESKTOP_VOICE_EVENT, { detail: { take: midTakeId, ended: true } }));
      expect(midTakeOn.onStopped).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener(VOICE_INPUT_FALLBACK_EVENT, fallbacks);
      writeVoiceInputSelection(SYSTEM_DEFAULT_VOICE_INPUT);
      noteAppVoice({ app_hold: true });
      delete win.__AVIBE_DESKTOP_SHELL__;
      delete win.__AVIBE_DESKTOP_VOICE__;
      delete win.__TAURI_INTERNALS__;
    }
  });

  it('ensureNativeCapturePermission asks natively when voicePermissionRequest is present and preserves old-App fallback', async () => {
    let permission: 'granted' | 'denied' | 'prompt' = 'prompt';
    let requestAnswer: 'granted' | 'denied' | 'prompt' = 'granted';
    const makeBridge = (capabilities: Record<string, number>) => {
      const call = vi.fn(async (method: string) => {
        if (method === 'voice.permission') return { state: permission };
        if (method === 'voice.requestPermission') {
          permission = requestAnswer;
          return { state: requestAnswer };
        }
        return null;
      });
      Object.defineProperty(window, 'avibeNative', {
        configurable: true,
        writable: true,
        value: {
          contract: 1,
          platform: 'ios',
          shellVersion: '1.0 (102)',
          capabilities,
          call,
          on: () => () => undefined,
        },
      });
      return call;
    };

    try {
      const oldCall = makeBridge({ voice: 1, voiceCapture: 2 });
      await expect(ensureNativeCapturePermission()).resolves.toBe(false);
      expect(oldCall).not.toHaveBeenCalledWith('voice.requestPermission', {});

      const newCall = makeBridge({ voice: 1, voicePermissionRequest: 1, voiceCapture: 2 });
      permission = 'prompt';
      requestAnswer = 'granted';
      await expect(ensureNativeCapturePermission()).resolves.toBe(true);
      expect(newCall).toHaveBeenCalledWith('voice.requestPermission', {});

      newCall.mockClear();
      await expect(ensureNativeCapturePermission()).resolves.toBe(true);
      expect(newCall).not.toHaveBeenCalledWith('voice.requestPermission', {});

      permission = 'prompt';
      requestAnswer = 'denied';
      await expect(ensureNativeCapturePermission()).rejects.toMatchObject({ name: 'NotAllowedError' });

      newCall.mockClear();
      await expect(ensureNativeCapturePermission()).rejects.toMatchObject({ name: 'NotAllowedError' });
      expect(newCall).not.toHaveBeenCalledWith('voice.requestPermission', {});

      permission = 'prompt';
      requestAnswer = 'prompt';
      await expect(ensureNativeCapturePermission()).rejects.toBeInstanceOf(TypeError);

      noteAppVoice({ app_hold: false });
      await expect(ensureNativeCapturePermission()).resolves.toBe(false);
    } finally {
      noteAppVoice({ app_hold: true });
      Reflect.deleteProperty(window, 'avibeNative');
    }
  });
});
