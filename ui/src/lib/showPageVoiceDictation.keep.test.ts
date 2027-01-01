// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { createElement } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { PendingVoiceTakes } from '../components/voice/PendingVoiceTakes';
import { noteVoiceStatus } from './voiceConsent';
import { ShowPageVoiceHost, ANNOTATION_VOICE_REQUEST_MESSAGE, type ShowPageVoiceEvent } from './showPageVoiceBridge';
import * as transcription from './voiceTranscription';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { CloudUnavailableError, type AvibeWebSocket } from './avibeFetch';
import { setLocalSnapshotPrincipal } from './localSnapshots';
import {
  ShowPageVoiceDictation,
  VOICE_REALTIME_FINISH_HEDGE_MS,
  type ShowPageVoiceDictationInput,
} from './showPageVoiceDictation';
import { isVoiceCaptureActive, VOICE_LEVEL_INTERVAL_MS, type VoiceRecordingPipelineOptions } from './voiceRecording';
import {
  VOICE_REALTIME_PROTOCOL,
  VoiceRealtimeSession,
  type VoiceRealtimeOptions,
} from './voiceRealtime';
import { deleteVoiceTake, isVoiceTakeLive, readVoiceTakeAudio, readVoiceTakes } from './voiceTakeStore';
import { finalizeVoiceDictation, VoiceTranscriptionError } from './voiceTranscription';

// A dictation that keeps its take on the device: a reload, a crash, or a surface that goes away
// loses none of what was said.

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const idle = () => new Promise((resolve) => setTimeout(resolve, 30));
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((nextResolve) => {
    resolve = nextResolve;
  });
  return { promise, resolve };
};
const testDictations = new Set<ShowPageVoiceDictation>();

const harness = (options: {
  input?: Partial<ShowPageVoiceDictationInput>;
  finalize?: ReturnType<typeof vi.fn>;
  realtimeFinish?: () => Promise<{ text: string; cleanup: 'success' | 'fallback' }>;
  onLiveChange?: (live: boolean) => void;
  /** Finishing writes the last segment and stops at once; false leaves it to the test. */
  stopOnFinish?: boolean;
} = {}) => {
  let pipeline!: VoiceRecordingPipelineOptions;
  let realtime!: VoiceRealtimeOptions;
  const realtimeAbort = vi.fn();
  const trackStop = vi.fn();
  const pipelineAbort = vi.fn();
  const stop = () => {
    pipeline.onSegment(new Blob(['tail'], { type: 'audio/wav' }), { durationMs: 20_000, overlapMs: 500, final: true });
    pipeline.onStopped('finish', { pendingSegmentCount: 1 });
  };
  const finish = vi.fn(() => {
    if (options.stopOnFinish ?? true) stop();
  });
  const enqueued: number[] = [];
  const dictation = new ShowPageVoiceDictation({
    before: '',
    after: '',
    keep: { target: 'ses_a', intent: 'send' },
    onLiveChange: options.onLiveChange,
    ...options.input,
  }, {
    getUserMedia: async () => ({ getTracks: () => [{ stop: trackStop }] }) as unknown as MediaStream,
    createRealtime: (realtimeOptions) => {
      realtime = realtimeOptions;
      return {
        start: async () => undefined,
        sendPcm: vi.fn(() => true),
        finish: options.realtimeFinish ?? (async () => { throw new Error('realtime unavailable'); }),
        abort: realtimeAbort,
      };
    },
    createQueue: () => ({
      enqueue: async (segment) => {
        enqueued.push(segment.sequence);
      },
    }),
    createPipeline: (pipelineOptions) => {
      pipeline = pipelineOptions;
      return { start: async () => true, abort: pipelineAbort, finish };
    },
    finalize: options.finalize ?? vi.fn(async () => ({ text: 'every word', cleanup: 'success' as const })),
    newDictationId: () => 'kept-take',
  });
  testDictations.add(dictation);
  return {
    dictation,
    finish,
    stop,
    realtimeAbort,
    trackStop,
    pipelineAbort,
    enqueued,
    pipeline: () => pipeline,
    realtime: () => realtime,
  };
};

afterEach(async () => {
  cleanup();
  for (const dictation of testDictations) {
    void dictation.done.catch(() => undefined);
    dictation.abort();
  }
  testDictations.clear();
  await idle();
  vi.restoreAllMocks();
  for (const take of await readVoiceTakes()) await deleteVoiceTake(take.id);
  setLocalSnapshotPrincipal(null);
});

describe('ShowPageVoiceDictation keeps its take', () => {
  it('shelves a cancelled take in memory alone, asks nothing of the network, and transcribes it when taken back', async () => {
    setLocalSnapshotPrincipal('local');
    const finalize = vi.fn(async () => ({ text: 'every word', cleanup: 'success' as const }));
    const take = harness({ finalize, stopOnFinish: false });
    await take.dictation.start();
    take.pipeline().onSegment(new Blob(['minute'], { type: 'audio/wav' }), { durationMs: 60_000, final: false });
    await vi.waitFor(async () => expect(await readVoiceTakes('ses_a')).toHaveLength(1));

    take.dictation.shelve();
    expect(take.finish).toHaveBeenCalledTimes(1);
    expect(take.realtimeAbort).toHaveBeenCalled();
    // Taken back before the capture wrote its last audio: it waits for that audio.
    expect(take.dictation.unshelve()).toBe(true);
    const words = take.dictation.done;
    await idle();
    expect(finalize).not.toHaveBeenCalled();
    expect(take.enqueued).toEqual([]);
    expect(await readVoiceTakes()).toEqual([]);

    take.stop();
    await expect(words).resolves.toBe('every word');
    expect(finalize).toHaveBeenCalledTimes(1);
    const [segments] = finalize.mock.calls[0] as unknown as [{ sequence: number; final: boolean }[]];
    expect(segments.map(({ sequence, final }) => [sequence, final])).toEqual([[0, false], [1, true]]);
    await idle();
    expect(await readVoiceTakes()).toEqual([]);
  });

  it('stops the uploads of a take whose live recognition had failed once it is shelved', async () => {
    let signal: AbortSignal | undefined;
    const dictation = new ShowPageVoiceDictation({ before: '', after: '' }, {
      getUserMedia: async () => ({ getTracks: () => [] }) as unknown as MediaStream,
      createRealtime: () => ({ start: async () => undefined, sendPcm: () => true, finish: vi.fn(), abort: vi.fn() }),
      createPipeline: () => ({ start: async () => true, abort: vi.fn(), finish: vi.fn() }),
      createQueue: (options) => {
        signal = options.signal;
        return { enqueue: async () => undefined };
      },
    });
    testDictations.add(dictation);
    await dictation.start();
    expect(signal?.aborted).toBe(false);
    dictation.shelve();
    expect(signal?.aborted).toBe(true);
  });

  it('frees the microphone when shelved, and closes at once when the reader stops waiting for a capture that never ends', async () => {
    setLocalSnapshotPrincipal('local');
    const take = harness({ stopOnFinish: false });
    await take.dictation.start();
    expect(isVoiceCaptureActive()).toBe(true);
    take.dictation.shelve();
    expect(isVoiceCaptureActive()).toBe(false);
    expect(take.dictation.unshelve()).toBe(true);
    await expect(take.dictation.setAside()).resolves.toBe(false);
    expect(take.pipelineAbort).toHaveBeenCalled();
    await expect(take.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
  });

  it('throws a shelved take away without sending any of it', async () => {
    setLocalSnapshotPrincipal('local');
    const finalize = vi.fn();
    const take = harness({ finalize });
    await take.dictation.start();
    take.dictation.shelve();
    await idle();
    take.dictation.abort();
    await expect(take.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
    expect(take.dictation.unshelve()).toBe(false);
    expect(finalize).not.toHaveBeenCalled();
    expect(take.enqueued).toEqual([]);
  });

  it('stores each segment as it is recorded, keeps the text until it lands, then forgets it', async () => {
    setLocalSnapshotPrincipal('local');
    const take = harness();
    await take.dictation.start();
    take.pipeline().onSegment(new Blob(['minute'], { type: 'audio/wav' }), { durationMs: 60_000, final: false });
    await vi.waitFor(async () => {
      expect((await readVoiceTakes('ses_a'))[0]).toMatchObject({ id: 'kept-take', status: 'recording' });
      expect(await (await readVoiceTakeAudio('kept-take')).get(0)?.text()).toBe('minute');
    });

    take.dictation.finish();
    await expect(take.dictation.done).resolves.toBe('every word');
    await vi.waitFor(async () => {
      expect((await readVoiceTakes('ses_a'))[0]).toMatchObject({ status: 'transcribed', text: 'every word' });
    });

    take.dictation.landed();
    await vi.waitFor(async () => expect(await readVoiceTakes()).toEqual([]));
  });

  it('keeps a take that could not be transcribed, with its audio, for later', async () => {
    setLocalSnapshotPrincipal('local');
    const take = harness({ finalize: vi.fn().mockRejectedValue(new VoiceTranscriptionError('unavailable')) });
    await take.dictation.start();
    take.dictation.finish();
    await expect(take.dictation.done).rejects.toMatchObject({ code: 'unavailable' });
    await vi.waitFor(async () => {
      expect((await readVoiceTakes('ses_a'))[0]).toMatchObject({ status: 'pending' });
      expect(await (await readVoiceTakeAudio('kept-take')).get(0)?.text()).toBe('tail');
    });
  });

  it('finishes a take whose surface went away, and leaves it on the device for the pending items', async () => {
    setLocalSnapshotPrincipal('local');
    const take = harness({ finalize: vi.fn().mockRejectedValue(new VoiceTranscriptionError('unavailable')) });
    await take.dictation.start();
    expect(isVoiceTakeLive('kept-take')).toBe(true);

    take.dictation.detach();
    expect(take.finish).toHaveBeenCalledOnce();
    await take.dictation.done.catch(() => undefined);
    await vi.waitFor(async () => {
      expect(isVoiceTakeLive('kept-take')).toBe(false);
      expect((await readVoiceTakes('ses_a'))[0]).toMatchObject({ status: 'pending' });
    });
  });

  it('forgets a take the reader discards', async () => {
    setLocalSnapshotPrincipal('local');
    const take = harness();
    await take.dictation.start();
    take.pipeline().onSegment(new Blob(['minute'], { type: 'audio/wav' }), { durationMs: 60_000, final: false });
    take.dictation.abort();
    await idle();
    await vi.waitFor(async () => expect(await readVoiceTakes()).toEqual([]));
  });
});

// The reader stops waiting for a take's words (the card's × while it is finalized): nothing more is
// asked of the network, nothing lands, and what was said is kept only when it was worth saying.
describe('ShowPageVoiceDictation set aside', () => {
  /** One second of the microphone at a level: speech, or a quiet room. */
  const second = (amplitude: number) => new Int16Array(16_000).map((_, index) => (index % 2 ? amplitude : -amplitude));
  const SPEECH = 3_000;
  const SILENCE = 0;
  /** A finalization that waits on the network until its signal aborts. */
  const slowFinalize = () => vi.fn((...[, , dependencies]: Parameters<typeof finalizeVoiceDictation>) => new Promise<never>((_, reject) => {
    dependencies?.signal?.addEventListener('abort', () => reject(new VoiceTranscriptionError('cancelled')));
  }));

  afterEach(() => {
    vi.useRealTimers();
  });

  /** Records `ms` of `amplitude`, as the clock and the recorder see it. */
  const record = (take: ReturnType<typeof harness>, ms: number, amplitude: number) => {
    for (let elapsed = 0; elapsed < ms; elapsed += 1_000) take.pipeline().onPcm?.(second(amplitude));
    vi.setSystemTime(Date.now() + ms);
  };

  it('stops the request it waits on and keeps a take that held speech for 3 s, for the reader', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    setLocalSnapshotPrincipal('local');
    const finalize = slowFinalize();
    const take = harness({ finalize });
    await take.dictation.start();
    record(take, 5_000, SPEECH);
    take.dictation.finish();
    await vi.waitFor(() => expect(finalize).toHaveBeenCalledOnce());
    const signal = finalize.mock.calls[0]![2]!.signal!;

    const kept = take.dictation.setAside();
    expect(signal.aborted).toBe(true);
    expect(take.realtimeAbort).toHaveBeenCalled();
    await expect(kept).resolves.toBe(true);
    await expect(take.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
    // On the device, with its audio, for the pending voice items: no surface holds it, and it is
    // marked so that no page tries it again on its own as it first shows it.
    await vi.waitFor(async () => {
      expect(isVoiceTakeLive('kept-take')).toBe(false);
      expect((await readVoiceTakes('ses_a'))[0]).toMatchObject({ id: 'kept-take', status: 'pending', setAside: true });
      expect(await (await readVoiceTakeAudio('kept-take')).get(0)?.text()).toBe('tail');
    });
    // A discard meant for the surface's own copy does not reach the kept take.
    take.dictation.abort();
    await idle();
    expect(await readVoiceTakes('ses_a')).toHaveLength(1);
    // Retargeting after setAside() moves the persisted take onto the adopted session without
    // losing its setAside flag or audio.
    take.dictation.retarget('ses_adopted');
    await vi.waitFor(async () => {
      expect(await readVoiceTakes('ses_a')).toEqual([]);
      expect((await readVoiceTakes('ses_adopted'))[0]).toMatchObject({
        id: 'kept-take',
        target: 'ses_adopted',
        status: 'pending',
        setAside: true,
      });
    });
  });

  it.each([
    { said: 'speech for 5 s', ms: 5_000, amplitude: SPEECH, tail: SPEECH, kept: true },
    { said: 'speech for 2 s', ms: 2_000, amplitude: SPEECH, tail: SPEECH, kept: false },
    { said: 'silence for 5 s', ms: 5_000, amplitude: SILENCE, tail: SILENCE, kept: false },
    // The audio the recorder flushes as it stops is judged with the rest.
    { said: 'silence for 5 s, then speech in its last audio', ms: 5_000, amplitude: SILENCE, tail: SPEECH, kept: true },
  ])('set aside while its last segment is still being written, $said is kept: $kept', async ({ ms, amplitude, tail, kept }) => {
    vi.useFakeTimers({ toFake: ['Date'] });
    setLocalSnapshotPrincipal('local');
    const finalize = vi.fn();
    const take = harness({ finalize, stopOnFinish: false });
    await take.dictation.start();
    record(take, ms, amplitude);
    take.dictation.finish();

    const decided = take.dictation.setAside();
    take.pipeline().onPcm?.(second(tail));
    take.stop();
    await expect(decided).resolves.toBe(kept);
    await expect(take.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
    await idle();
    await vi.waitFor(async () => {
      expect(isVoiceTakeLive('kept-take')).toBe(false);
      const takes = await readVoiceTakes('ses_a');
      if (!kept) {
        expect(takes).toEqual([]);
        return;
      }
      expect(takes[0]).toMatchObject({ status: 'pending' });
      expect(await (await readVoiceTakeAudio('kept-take')).get(0)?.text()).toBe('tail');
    });
    // Nothing is asked of recognition once the reader stopped waiting.
    expect(finalize).not.toHaveBeenCalled();
  });
});

describe('ShowPageVoiceDictation says when live recognition is not working', () => {
  const speak = (pipeline: VoiceRecordingPipelineOptions, ms: number, rms = 0.05) => {
    for (let elapsed = 0; elapsed < ms; elapsed += VOICE_LEVEL_INTERVAL_MS) pipeline.onLevel?.(rms);
  };

  it('takes speech that brings no live preview after realtime is active as stalled, and switches to progressive HTTP', async () => {
    setLocalSnapshotPrincipal(null);
    const onLiveChange = vi.fn();
    const enableProgressiveFallback = vi.fn();
    let pipeline!: VoiceRecordingPipelineOptions;
    const enqueued: number[] = [];
    const realtimeAbort = vi.fn();
    const startReady = deferred<void>();
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      onLiveChange,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: () => ({
        start: () => startReady.promise,
        sendPcm: vi.fn(() => true),
        finish: async () => ({ text: 'unused', cleanup: 'success' as const }),
        abort: realtimeAbort,
      }),
      createQueue: () => ({ enqueue: async (segment) => { enqueued.push(segment.sequence); } }),
      createPipeline: (pipelineOptions) => {
        pipeline = pipelineOptions;
        return { start: async () => true, abort: vi.fn(), finish: vi.fn(), enableProgressiveFallback };
      },
    });
    testDictations.add(dictation);
    await dictation.start();
    pipeline.onSegment(new Blob(['minute'], { type: 'audio/wav' }), { durationMs: 60_000, final: false });

    // Speech while the WebSocket handshake is still connecting must never trip the liveness cutoff.
    speak(pipeline, 7_000);
    expect(onLiveChange).not.toHaveBeenCalled();
    expect(realtimeAbort).not.toHaveBeenCalled();

    // Once realtime becomes active, 5.5 s without preview waits; crossing 6 s switches to HTTP fallback.
    startReady.resolve(undefined);
    await Promise.resolve();
    await Promise.resolve();
    speak(pipeline, 5_500);
    expect(onLiveChange).not.toHaveBeenCalled();
    speak(pipeline, 600);
    expect(onLiveChange).toHaveBeenCalledWith(false);
    expect(realtimeAbort).toHaveBeenCalledOnce();
    expect(enableProgressiveFallback).toHaveBeenCalledOnce();
    expect(enqueued).toEqual([0]);
  });

  it('keeps waiting on a realtime path whose previews come, and through silence', async () => {
    setLocalSnapshotPrincipal(null);
    const onLiveChange = vi.fn();
    const take = harness({ onLiveChange });
    await take.dictation.start();
    for (let second = 0; second < 10; second += 1) {
      speak(take.pipeline(), 1_000);
      take.realtime().onPreview?.({ text: 'words', stash: '' });
    }
    speak(take.pipeline(), 30_000, 0.005);
    expect(onLiveChange).not.toHaveBeenCalled();
    expect(take.realtimeAbort).not.toHaveBeenCalled();
  });

  it('reconnects once on a transient socket drop, replays buffered PCM from frame 0 without duplicating, and falls back if the retry also fails', async () => {
    setLocalSnapshotPrincipal(null);
    noteVoiceStatus({ available: true, consent: 'granted' });
    const onLiveChange = vi.fn();
    const enableProgressiveFallback = vi.fn();
    let pipeline!: VoiceRecordingPipelineOptions;
    const sessions: Array<{
      options: VoiceRealtimeOptions;
      sent: Int16Array[];
      abort: ReturnType<typeof vi.fn>;
    }> = [];
    const dictation = new ShowPageVoiceDictation({ before: '', after: '', onLiveChange }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        const sent: Int16Array[] = [];
        const abort = vi.fn();
        sessions.push({ options, sent, abort });
        return {
          start: async () => undefined,
          sendPcm: vi.fn((samples: Int16Array) => {
            sent.push(samples);
            return true;
          }),
          finish: async () => ({ text: 'reconnected words', cleanup: 'success' as const }),
          abort,
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (pipelineOptions) => {
        pipeline = pipelineOptions;
        return {
          start: async () => true,
          abort: vi.fn(),
          enableProgressiveFallback,
          finish: () => {
            pipeline.onSegment(new Blob(['tail'], { type: 'audio/wav' }), { durationMs: 2_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
    });
    testDictations.add(dictation);
    await dictation.start();

    // Frame 0 (touch-down audio) and frame 1 reach attempt #1 before it drops.
    const f0 = new Int16Array(1_600).fill(500);
    const f1 = new Int16Array(1_600).fill(600);
    const f2 = new Int16Array(1_600).fill(700);
    pipeline.onPcm?.(f0);
    pipeline.onPcm?.(f1);
    expect(sessions).toHaveLength(1);

    // Transient drop on attempt #1 -> silent single reconnect replaying f0, f1 in exact order.
    sessions[0]!.options.onError?.(new Error('realtime_closed'));
    expect(onLiveChange).not.toHaveBeenCalled();
    expect(enableProgressiveFallback).not.toHaveBeenCalled();
    expect(sessions).toHaveLength(2);
    expect(sessions[1]!.sent).toEqual([f0, f1]);

    // Live frame 2 goes only to attempt #2 after replay, never duplicated.
    pipeline.onPcm?.(f2);
    expect(sessions[1]!.sent).toEqual([f0, f1, f2]);

    // Stale error from attempt #1 is ignored; preview and finish succeed on attempt #2.
    sessions[0]!.options.onError?.(new Error('realtime_closed'));
    expect(onLiveChange).not.toHaveBeenCalled();
    sessions[1]!.options.onPreview?.({ text: 'reconnected', stash: '' });
    dictation.finish();
    await expect(dictation.done).resolves.toBe('reconnected words');
    expect(dictation.metrics()).toMatchObject({
      realtime: true,
      firstPreviewMs: expect.any(Number),
      stopToFinalMs: expect.any(Number),
    });

    // If the retry ALSO fails, live mode ends at once and progressive HTTP fallback activates.
    const onLiveChange2 = vi.fn();
    const enableProgressiveFallback2 = vi.fn();
    const sessions2: VoiceRealtimeOptions[] = [];
    const d2 = new ShowPageVoiceDictation({ before: '', after: '', onLiveChange: onLiveChange2 }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        sessions2.push(options);
        return { start: async () => undefined, sendPcm: vi.fn(() => true), finish: vi.fn(), abort: vi.fn() };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: () => ({ start: async () => true, abort: vi.fn(), finish: vi.fn(), enableProgressiveFallback: enableProgressiveFallback2 }),
    });
    testDictations.add(d2);
    await d2.start();
    sessions2[0]!.onError?.(new Error('realtime_closed'));
    expect(onLiveChange2).not.toHaveBeenCalled();
    sessions2[1]!.onError?.(new Error('realtime_closed'));
    expect(onLiveChange2).toHaveBeenCalledExactlyOnceWith(false);
    expect(enableProgressiveFallback2).toHaveBeenCalledOnce();
  });

  it('never reconnects after cancel (abort or shelve) or consent withdrawal', async () => {
    setLocalSnapshotPrincipal(null);
    noteVoiceStatus({ available: true, consent: 'granted' });
    const sessions: VoiceRealtimeOptions[] = [];
    const d = new ShowPageVoiceDictation({ before: '', after: '' }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        sessions.push(options);
        return { start: async () => undefined, sendPcm: vi.fn(() => true), finish: vi.fn(), abort: vi.fn() };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: () => ({ start: async () => true, abort: vi.fn(), finish: vi.fn() }),
    });
    testDictations.add(d);
    await d.start();
    d.shelve();
    sessions[0]!.onError?.(new Error('realtime_closed'));
    expect(sessions).toHaveLength(1);
  });

  it('falls back cleanly to HTTP with zero word loss when a slow reconnect fills the real VoiceRealtimeSession queue', async () => {
    setLocalSnapshotPrincipal(null);
    noteVoiceStatus({ available: true, consent: 'granted' });
    const makeFakeSocket = () => {
      const listeners = new Map<string, Set<(event: unknown) => void>>();
      const sent: string[] = [];
      const socket = {
        readyState: WebSocket.CONNECTING as number,
        send: vi.fn((data: string) => { sent.push(data); }),
        close: vi.fn(() => { socket.readyState = WebSocket.CLOSED; }),
        addEventListener: (type: string, listener: (event: unknown) => void) => {
          const set = listeners.get(type) ?? new Set();
          set.add(listener);
          listeners.set(type, set);
        },
        removeEventListener: (type: string, listener: (event: unknown) => void) => {
          listeners.get(type)?.delete(listener);
        },
      };
      const emit = (type: string, event: unknown = {}) => {
        for (const listener of [...(listeners.get(type) ?? [])]) listener(event);
      };
      return { socket, sent, emit };
    };
    const sockets: Array<ReturnType<typeof makeFakeSocket>> = [];
    const onLiveChange = vi.fn();
    const enableProgressiveFallback = vi.fn();
    const enqueued: number[] = [];
    let pipeline!: VoiceRecordingPipelineOptions;
    const finalize = vi.fn(async () => ({ text: 'full 20s HTTP transcript', cleanup: 'success' as const }));

    const dictation = new ShowPageVoiceDictation({ before: '', after: '', onLiveChange }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => new VoiceRealtimeSession({
        ...options,
        openSocket: async () => {
          const fake = makeFakeSocket();
          sockets.push(fake);
          return { socket: fake.socket as unknown as AvibeWebSocket, capabilities: [] };
        },
      }),
      createQueue: () => ({
        enqueue: async (segment) => { enqueued.push(segment.sequence); },
      }),
      createPipeline: (pipelineOptions) => {
        pipeline = pipelineOptions;
        return {
          start: async () => true,
          abort: vi.fn(),
          enableProgressiveFallback,
          finish: () => {
            pipeline.onSegment(new Blob(['seg-0'], { type: 'audio/wav' }), { durationMs: 15_000, final: false });
            pipeline.onSegment(new Blob(['seg-1'], { type: 'audio/wav' }), { durationMs: 5_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 2 });
          },
        };
      },
      finalize,
    });
    testDictations.add(dictation);
    await dictation.start();
    await vi.waitFor(() => expect(sockets).toHaveLength(1));

    // Socket #1 opens and becomes ready, streams 11 s (110 x 100 ms frames), then drops.
    sockets[0]!.socket.readyState = WebSocket.OPEN;
    sockets[0]!.emit('open');
    await vi.waitFor(() => expect(sockets[0]!.sent.some((raw) => raw.includes('"type":"start"'))).toBe(true));
    sockets[0]!.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
    await Promise.resolve();
    for (let i = 0; i < 110; i += 1) {
      pipeline.onPcm?.(new Int16Array(1_600).fill(500));
    }
    sockets[0]!.socket.readyState = WebSocket.CLOSED;
    sockets[0]!.emit('close');

    // Socket #2 is created and still connecting; 110 replayed frames are already buffered in it.
    await vi.waitFor(() => expect(sockets).toHaveLength(2));
    expect(onLiveChange).not.toHaveBeenCalled();

    // 18 more live frames fill the 128-frame pre-start buffer; frame 129 makes sendPcm return false.
    for (let i = 0; i < 18; i += 1) {
      pipeline.onPcm?.(new Int16Array(1_600).fill(500));
    }
    expect(onLiveChange).not.toHaveBeenCalled();
    pipeline.onPcm?.(new Int16Array(1_600).fill(500));

    // Overflow aborts socket #2 immediately and hands the entire recording to progressive HTTP.
    expect(onLiveChange).toHaveBeenCalledExactlyOnceWith(false);
    expect(enableProgressiveFallback).toHaveBeenCalledOnce();
    expect(sockets[1]!.socket.close).toHaveBeenCalled();

    // Even if socket #2 later tried to open, dictation must finalize over HTTP with zero word loss.
    sockets[1]!.socket.readyState = WebSocket.OPEN;
    sockets[1]!.emit('open');
    dictation.finish();
    await expect(dictation.done).resolves.toBe('full 20s HTTP transcript');
    expect(finalize).toHaveBeenCalledOnce();
    expect(enqueued).toEqual([0]);
    expect(dictation.metrics().realtime).toBe(false);
  });

  it('bounds a hanging realtime connection without retrying a handshake timeout', async () => {
    setLocalSnapshotPrincipal(null);
    noteVoiceStatus({ available: true, consent: 'granted' });

    // 1. Handshake timeout (`realtime_timeout`) falls back immediately without a second 8 s attempt.
    const onLiveChange1 = vi.fn();
    const enableProgressiveFallback1 = vi.fn();
    const sessions1: VoiceRealtimeOptions[] = [];
    const d1 = new ShowPageVoiceDictation({ before: '', after: '', onLiveChange: onLiveChange1 }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        sessions1.push(options);
        return { start: async () => undefined, sendPcm: vi.fn(() => true), finish: vi.fn(), abort: vi.fn() };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: () => ({ start: async () => true, abort: vi.fn(), finish: vi.fn(), enableProgressiveFallback: enableProgressiveFallback1 }),
    });
    testDictations.add(d1);
    await d1.start();
    sessions1[0]!.onError?.(new Error('realtime_timeout'));
    expect(sessions1).toHaveLength(1);
    expect(onLiveChange1).toHaveBeenCalledExactlyOnceWith(false);
    expect(enableProgressiveFallback1).toHaveBeenCalledOnce();

    // 2. Continuous speech while still connecting crosses the 8 s connect speech cap and falls back.
    const onLiveChange2 = vi.fn();
    const enableProgressiveFallback2 = vi.fn();
    const realtimeAbort2 = vi.fn();
    let pipeline2!: VoiceRecordingPipelineOptions;
    const d2 = new ShowPageVoiceDictation({ before: '', after: '', onLiveChange: onLiveChange2 }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: () => ({
        start: () => new Promise(() => undefined),
        sendPcm: vi.fn(() => true),
        finish: vi.fn(),
        abort: realtimeAbort2,
      }),
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (pipelineOptions) => {
        pipeline2 = pipelineOptions;
        return { start: async () => true, abort: vi.fn(), finish: vi.fn(), enableProgressiveFallback: enableProgressiveFallback2 };
      },
    });
    testDictations.add(d2);
    await d2.start();
    speak(pipeline2, 7_500);
    expect(onLiveChange2).not.toHaveBeenCalled();
    speak(pipeline2, 600);
    expect(onLiveChange2).toHaveBeenCalledExactlyOnceWith(false);
    expect(realtimeAbort2).toHaveBeenCalledOnce();
    expect(enableProgressiveFallback2).toHaveBeenCalledOnce();
  });
});

describe('native App Lock discards only unfinished dictation', () => {
  let revision = 20000;
  it('keeps a disposed retry owner until its result reaches the same pending take', async () => {
    const signal = (locked: boolean) => act(() => {
      Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: ++revision, locked } });
      window.dispatchEvent(new Event('avibe:voice-lock'));
    });
    setLocalSnapshotPrincipal('local'); noteVoiceStatus({ consent: 'granted' });
    let finishRetry!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn()
      .mockRejectedValueOnce(new VoiceTranscriptionError('unavailable'))
      .mockImplementationOnce(() => new Promise((resolve) => { finishRetry = resolve; }));
    const pendingRetry = vi.spyOn(transcription, 'finalizeVoiceDictation');
    let take!: ReturnType<typeof harness>;
    const events: ShowPageVoiceEvent[] = [];
    const host = new ShowPageVoiceHost({ post: (event) => events.push(event),
      availability: async () => ({ available: true, maxFileBytes: null }),
      keep: () => ({ target: 'ses_a', intent: 'insert' }),
      createSession: (input) => {
        take = harness({ input, finalize });
        return take.dictation;
      } });
    const request = { type: ANNOTATION_VOICE_REQUEST_MESSAGE, action: 'start', requestId: 'retry-dispose', before: '', after: '' };
    try {
      signal(false); host.handle(request);
      await vi.waitFor(() => expect(events.some((event) => event.kind === 'started')).toBe(true));
      take.dictation.finish();
      await vi.waitFor(() => expect(events.at(-1)).toMatchObject({ retryable: true }));
      host.handle({ ...request, action: 'retry' });
      await vi.waitFor(() => expect(finalize).toHaveBeenCalledTimes(2));
      signal(true); host.dispose(); host.dispose();
      const insert = vi.fn(() => true); const send = vi.fn(async () => true);
      render(createElement(PendingVoiceTakes, { target: 'ses_a', onInsert: insert, onSend: send }));
      for (const locked of [true, false]) {
        signal(locked);
        fireEvent(window, new Event('online')); fireEvent(document, new Event('visibilitychange'));
        await act(idle);
        expect(isVoiceTakeLive('kept-take')).toBe(true);
        expect(pendingRetry).not.toHaveBeenCalled();
      }
      signal(true);
      await act(async () => finishRetry({ text: 'one preserved result', cleanup: 'success' }));
      const button = await screen.findByRole('button', { name: 'voice.pending.insert' });
      expect(events.some((event) => event.kind === 'result')).toBe(false);
      expect(pendingRetry).not.toHaveBeenCalled(); expect(finalize).toHaveBeenCalledTimes(2);
      fireEvent.click(button); expect(insert).not.toHaveBeenCalled();
      signal(false); fireEvent.click(button);
      await vi.waitFor(() => expect(insert).toHaveBeenCalledExactlyOnceWith('one preserved result'));
      expect(send).not.toHaveBeenCalled(); expect(pendingRetry).not.toHaveBeenCalled();
      await vi.waitFor(async () => expect(await readVoiceTakes()).toEqual([]));
    } finally { host.dispose(); Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__'); }
  });

  it('disposes a settled Show owner into visible pending audio without retrying while locked or on reload', async () => {
    const signal = (locked: boolean) => act(() => {
      Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: ++revision, locked } });
      window.dispatchEvent(new Event('avibe:voice-lock'));
    });
    setLocalSnapshotPrincipal('local'); noteVoiceStatus({ consent: 'granted' });
    const retry = vi.spyOn(transcription, 'finalizeVoiceDictation').mockResolvedValue({ text: 'recovered from pending', cleanup: 'success' });
    let take!: ReturnType<typeof harness>;
    const events: ShowPageVoiceEvent[] = [];
    const host = new ShowPageVoiceHost({ post: (event) => events.push(event),
      availability: async () => ({ available: true, maxFileBytes: null }),
      keep: () => ({ target: 'ses_a', intent: 'insert' }),
      createSession: (input) => {
        take = harness({ input, finalize: vi.fn().mockRejectedValue(new VoiceTranscriptionError('unavailable')) });
        return take.dictation;
      } });
    try {
      signal(false);
      host.handle({ type: ANNOTATION_VOICE_REQUEST_MESSAGE, action: 'start', requestId: 'kept', before: '', after: '' });
      await vi.waitFor(() => expect(events.some((event) => event.kind === 'started')).toBe(true));
      take.dictation.finish();
      await vi.waitFor(() => expect(events.at(-1)).toMatchObject({ retryable: true }));
      signal(true); host.dispose(); host.dispose();
      await vi.waitFor(() => expect(isVoiceTakeLive('kept-take')).toBe(false));
      const insert = vi.fn(() => true); const send = vi.fn(async () => true);
      const pending = () => render(createElement(PendingVoiceTakes, { target: 'ses_a', onInsert: insert, onSend: send }));
      let view = pending();
      await screen.findByRole('button', { name: 'voice.retry' });
      for (let reload = 0; reload < 2; reload++) {
        fireEvent(window, new Event('online')); fireEvent(document, new Event('visibilitychange'));
        await act(idle); expect(retry).not.toHaveBeenCalled();
        view.unmount(); view = pending();
        await screen.findByRole('button', { name: 'voice.retry' });
      }
      expect(await readVoiceTakeAudio('kept-take')).toHaveProperty('size', 1);
      signal(false); fireEvent(window, new Event('online'));
      const button = await screen.findByRole('button', { name: 'voice.pending.insert' });
      expect(retry).toHaveBeenCalledOnce(); expect(insert).not.toHaveBeenCalled(); expect(send).not.toHaveBeenCalled();
      fireEvent.click(button);
      await vi.waitFor(() => expect(insert).toHaveBeenCalledExactlyOnceWith('recovered from pending'));
      expect(send).not.toHaveBeenCalled(); expect(retry).toHaveBeenCalledOnce();
      await vi.waitFor(async () => expect(await readVoiceTakes()).toEqual([]));
    } finally { host.dispose(); Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__'); }
  });

  it.each(['listening', 'finishing', 'detached'] as const)('aborts %s resources and rejects late segments without keeping a take', async (phase) => {
    setLocalSnapshotPrincipal('local');
    const take = harness({ realtimeFinish: () => new Promise(() => {}) });
    try {
      await take.dictation.start();
      take.pipeline().onSegment(new Blob(['before']), { durationMs: 2000, final: false });
      await vi.waitFor(async () => expect((await readVoiceTakes()).length).toBe(1));
      if (phase === 'finishing') take.dictation.finish();
      if (phase === 'detached') take.dictation.detach();
      Object.assign(window, { __AVIBE_VOICE_LOCK__: { revision: ++revision, locked: true } });
      window.dispatchEvent(new Event('avibe:voice-lock'));
      await expect(take.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
      expect(take.trackStop).toHaveBeenCalled(); expect(take.pipelineAbort).toHaveBeenCalled();
      expect(take.realtimeAbort).toHaveBeenCalled();
      take.pipeline().onSegment(new Blob(['after']), { durationMs: 2000, final: true });
      take.pipeline().onStopped('finish', { pendingSegmentCount: 1 });
      await vi.waitFor(async () => expect(await readVoiceTakes()).toEqual([]));
    } finally { Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__'); }
  });
});

describe('ShowPageVoiceDictation finish HTTP hedging and handshake metrics', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('never starts HTTP hedging when realtime finishes before 4 s and preserves handshake timings', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    let resolveRealtime!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(async () => ({ text: 'http words', cleanup: 'success' as const }));
    let pipeline!: VoiceRecordingPipelineOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: () => ({
        start: async () => undefined,
        sendPcm: () => true,
        finish: () => new Promise((resolve) => { resolveRealtime = resolve; }),
        abort: vi.fn(),
        timings: () => ({ tokenMs: 12, wsOpenMs: 280, readyMs: 190 }),
      }),
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['seg0']), { durationMs: 4000, final: false });
            pipeline.onSegment(new Blob(['seg1']), { durationMs: 1000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 2 });
          },
        };
      },
      finalize,
      newDictationId: () => 'hedge-fast',
    });
    testDictations.add(dictation);
    await dictation.start();
    pipeline.onLevel(0.2);
    dictation.finish();
    await vi.advanceTimersByTimeAsync(1_200);
    expect(finalize).not.toHaveBeenCalled();
    resolveRealtime({ text: 'fast live text', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('fast live text');
    expect(finalize).not.toHaveBeenCalled();
    expect(dictation.metrics()).toMatchObject({
      realtime: true,
      tokenMs: 12,
      wsOpenMs: 280,
      readyMs: 190,
    });
    expect(dictation.metrics().realtimeHedged).toBeUndefined();
    expect(dictation.metrics().realtimeError).toBeUndefined();
  });

  it('hedges over HTTP after 4 s when realtime finish hangs, aborts the hung socket, and returns complete HTTP text', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    let resolveHttp!: (result: { text: string; cleanup: 'success' }) => void;
    let hedgeSignal: AbortSignal | undefined;
    const finalize = vi.fn((_segments, _input, deps) => {
      hedgeSignal = deps?.signal;
      return new Promise<{ text: string; cleanup: 'success' }>((resolve) => { resolveHttp = resolve; });
    });
    const take = harness({
      realtimeFinish: () => new Promise(() => undefined),
      finalize,
    });
    await take.dictation.start();
    take.pipeline().onLevel(0.2);
    take.dictation.finish();
    await vi.advanceTimersByTimeAsync(VOICE_REALTIME_FINISH_HEDGE_MS - 1);
    expect(finalize).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(finalize).toHaveBeenCalledTimes(1);
    expect(hedgeSignal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1_500);
    resolveHttp({ text: 'complete http rescue', cleanup: 'success' });
    await expect(take.dictation.done).resolves.toBe('complete http rescue');
    expect(take.realtimeAbort).toHaveBeenCalled();
    expect(take.dictation.metrics()).toMatchObject({
      realtime: false,
      realtimeHedged: true,
      realtimeError: 'finish_hedged',
    });
    expect(take.dictation.metrics().stopToFinalMs).toBeGreaterThanOrEqual(VOICE_REALTIME_FINISH_HEDGE_MS + 1_500);
  });

  it('cancels a multi-segment HTTP hedge immediately when slow realtime answers at 6 s and never returns a partial set', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    let resolveRealtime!: (result: { text: string; cleanup: 'success' }) => void;
    let hedgeSignal: AbortSignal | undefined;
    let receivedSegmentCount = 0;
    const finalize = vi.fn((segments, _input, deps) => {
      receivedSegmentCount = segments.length;
      hedgeSignal = deps?.signal;
      return new Promise<{ text: string; cleanup: 'success' }>((_resolve, reject) => {
        deps?.signal?.addEventListener('abort', () => reject(new VoiceTranscriptionError('cancelled')), { once: true });
      });
    });
    let pipeline!: VoiceRecordingPipelineOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: () => ({
        start: async () => undefined,
        sendPcm: () => true,
        finish: () => new Promise((resolve) => { resolveRealtime = resolve; }),
        abort: vi.fn(),
      }),
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['seg0']), { durationMs: 15_000, final: false });
            pipeline.onSegment(new Blob(['seg1']), { durationMs: 15_000, final: false });
            pipeline.onSegment(new Blob(['seg2']), { durationMs: 10_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 3 });
          },
        };
      },
      finalize,
      newDictationId: () => 'hedge-slow-rt',
    });
    testDictations.add(dictation);
    await dictation.start();
    pipeline.onLevel(0.2);
    dictation.finish();
    await vi.advanceTimersByTimeAsync(VOICE_REALTIME_FINISH_HEDGE_MS);
    expect(finalize).toHaveBeenCalledTimes(1);
    expect(receivedSegmentCount).toBe(3);
    expect(hedgeSignal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(2_000);
    resolveRealtime({ text: 'complete slow live answer', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('complete slow live answer');
    expect(hedgeSignal?.aborted).toBe(true);
    expect(dictation.metrics()).toMatchObject({
      realtime: true,
      realtimeHedged: true,
    });
    expect(dictation.metrics().realtimeError).toBeUndefined();
  });

  it('yields to the full HTTP upload if realtime had a mid-take reconnect and then stalls past 4 s on finish', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    let created = 0;
    let firstOptions!: VoiceRealtimeOptions;
    const secondAbort = vi.fn();
    let resolveSecondFinish!: (result: { text: string; cleanup: 'success' }) => void;
    let resolveHttp!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(() => new Promise<{ text: string; cleanup: 'success' }>((resolve) => {
      resolveHttp = resolve;
    }));
    let pipeline!: VoiceRecordingPipelineOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        created += 1;
        if (created === 1) {
          firstOptions = options;
          return {
            start: async () => undefined,
            sendPcm: () => true,
            finish: async () => ({ text: 'unused', cleanup: 'success' as const }),
            abort: vi.fn(),
          };
        }
        return {
          start: async () => undefined,
          sendPcm: () => true,
          finish: () => new Promise((resolve) => { resolveSecondFinish = resolve; }),
          abort: secondAbort,
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['full-audio']), { durationMs: 6_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
      newDictationId: () => 'hedge-after-reconnect',
    });
    testDictations.add(dictation);
    await dictation.start();
    pipeline.onPcm(new Int16Array([1000, -1000]));
    pipeline.onLevel(0.2);
    firstOptions.onError?.(new Error('realtime_closed'));
    expect(created).toBe(2);
    dictation.finish();
    await vi.advanceTimersByTimeAsync(VOICE_REALTIME_FINISH_HEDGE_MS);
    expect(finalize).toHaveBeenCalledTimes(1);
    expect(secondAbort).toHaveBeenCalled();
    // Even if the aborted reconnected realtime resolves later, the full HTTP upload wins.
    resolveSecondFinish({ text: 'late reconnected partial', cleanup: 'success' });
    await vi.advanceTimersByTimeAsync(500);
    resolveHttp({ text: 'complete upload after reconnect', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('complete upload after reconnect');
    expect(dictation.metrics()).toMatchObject({ realtime: false, realtimeHedged: true });
  });

  it('stops both realtime and HTTP hedge on cancel/setAside before or after 4 s, and keeps shelve/unshelve clean', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    // Cancel before 4 s: hedge timer is cleared and never sends HTTP.
    const earlyFinalize = vi.fn(async () => ({ text: 'never', cleanup: 'success' as const }));
    const early = harness({ realtimeFinish: () => new Promise(() => undefined), finalize: earlyFinalize });
    await early.dictation.start();
    early.pipeline().onLevel(0.2);
    early.dictation.finish();
    await vi.advanceTimersByTimeAsync(2_000);
    early.dictation.abort();
    await expect(early.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(earlyFinalize).not.toHaveBeenCalled();
    expect(early.realtimeAbort).toHaveBeenCalled();

    // Cancel after 4 s during active race: aborts BOTH realtime and HTTP hedge signal.
    let activeHedgeSignal: AbortSignal | undefined;
    const lateFinalize = vi.fn((_segments, _input, deps) => {
      activeHedgeSignal = deps?.signal;
      return new Promise<{ text: string; cleanup: 'success' }>((_resolve, reject) => {
        deps?.signal?.addEventListener('abort', () => reject(new VoiceTranscriptionError('cancelled')), { once: true });
      });
    });
    const late = harness({ realtimeFinish: () => new Promise(() => undefined), finalize: lateFinalize });
    await late.dictation.start();
    late.pipeline().onLevel(0.2);
    late.dictation.finish();
    await vi.advanceTimersByTimeAsync(VOICE_REALTIME_FINISH_HEDGE_MS + 1_000);
    expect(lateFinalize).toHaveBeenCalledTimes(1);
    expect(activeHedgeSignal?.aborted).toBe(false);
    late.dictation.abort();
    await expect(late.dictation.done).rejects.toMatchObject({ code: 'cancelled' });
    expect(activeHedgeSignal?.aborted).toBe(true);
    expect(late.realtimeAbort).toHaveBeenCalled();

    // Shelve (Cancel with Undo) sends nothing while shelved, then unshelve runs clean HTTP.
    const shelveFinalize = vi.fn(async () => ({ text: 'restored after undo', cleanup: 'success' as const }));
    const shelved = harness({ realtimeFinish: () => new Promise(() => undefined), finalize: shelveFinalize });
    await shelved.dictation.start();
    shelved.pipeline().onLevel(0.2);
    shelved.dictation.shelve();
    await vi.advanceTimersByTimeAsync(5_000);
    expect(shelveFinalize).not.toHaveBeenCalled();
    expect(shelved.dictation.unshelve()).toBe(true);
    await expect(shelved.dictation.done).resolves.toBe('restored after undo');
    expect(shelveFinalize).toHaveBeenCalledTimes(1);
  });

  it('keeps the take once in pending voice items when both realtime and HTTP hedge fail, preserving succeeded segment receipts', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    let rejectRealtime!: (error: unknown) => void;
    let rejectHttp!: (error: unknown) => void;
    const retryQueueEnqueued: number[] = [];
    let retrySegmentsSeen: string[] = [];
    let calls = 0;
    const finalize = vi.fn((segments) => {
      calls += 1;
      if (calls === 1) {
        segments[0].receipt = 'rcpt-seg0';
        return new Promise<{ text: string; cleanup: 'success' }>((_resolve, reject) => {
          rejectHttp = reject;
        });
      }
      retrySegmentsSeen = segments.filter((s: { final?: boolean }) => !s.final).map((s: { receipt?: string }) => s.receipt ?? '');
      return Promise.resolve({ text: 'retried cleanly', cleanup: 'success' as const });
    });
    let pipeline!: VoiceRecordingPipelineOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: () => ({
        start: async () => undefined,
        sendPcm: () => true,
        finish: () => new Promise((_resolve, reject) => { rejectRealtime = reject; }),
        abort: vi.fn(),
      }),
      createQueue: () => ({
        enqueue: async (segment) => {
          retryQueueEnqueued.push(segment.sequence);
        },
      }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['seg0']), { durationMs: 15_000, final: false });
            pipeline.onSegment(new Blob(['seg1']), { durationMs: 5_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 2 });
          },
        };
      },
      finalize,
      newDictationId: () => 'hedge-both-fail',
    });
    testDictations.add(dictation);
    await dictation.start();
    pipeline.onLevel(0.2);
    dictation.finish();
    await vi.advanceTimersByTimeAsync(VOICE_REALTIME_FINISH_HEDGE_MS);
    expect(finalize).toHaveBeenCalledTimes(1);
    rejectRealtime(new Error('realtime_timeout'));
    await Promise.resolve();
    rejectHttp(new VoiceTranscriptionError('unavailable'));
    await expect(dictation.done).rejects.toMatchObject({ code: 'unavailable' });
    vi.useRealTimers();
    await vi.waitFor(async () => {
      const kept = await readVoiceTakes();
      expect(kept).toHaveLength(1);
      expect(kept[0].id).toBe('hedge-both-fail');
    });
    await expect(dictation.retry({ before: '', after: '' })).resolves.toBe('retried cleanly');
    expect(retrySegmentsSeen).toEqual(['rcpt-seg0']);
    expect(retryQueueEnqueued).toEqual([]);
  });

  it('suppresses the legacy upload queue when realtime errors after the HTTP hedge has started', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const legacyEnqueued: number[] = [];
    let realtimeOptions!: VoiceRealtimeOptions;
    let rejectRealtime!: (error: unknown) => void;
    let resolveHttp!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(() => new Promise<{ text: string; cleanup: 'success' }>((resolve) => {
      resolveHttp = resolve;
    }));
    let pipeline!: VoiceRecordingPipelineOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        realtimeOptions = options;
        return {
          start: async () => undefined,
          sendPcm: () => true,
          finish: () => new Promise((_resolve, reject) => { rejectRealtime = reject; }),
          abort: vi.fn(),
        };
      },
      createQueue: () => ({
        enqueue: async (segment) => {
          legacyEnqueued.push(segment.sequence);
        },
      }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['seg0']), { durationMs: 15_000, final: false });
            pipeline.onSegment(new Blob(['seg1']), { durationMs: 5_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 2 });
          },
        };
      },
      finalize,
      newDictationId: () => 'hedge-no-dup-queue',
    });
    testDictations.add(dictation);
    await dictation.start();
    pipeline.onLevel(0.2);
    dictation.finish();
    await vi.advanceTimersByTimeAsync(VOICE_REALTIME_FINISH_HEDGE_MS);
    expect(finalize).toHaveBeenCalledTimes(1);
    // Simulate realtime socket failing during the active hedge race.
    realtimeOptions.onError?.(new Error('realtime_closed'));
    rejectRealtime(new Error('realtime_closed'));
    await Promise.resolve();
    expect(legacyEnqueued).toEqual([]);
    resolveHttp({ text: 'single http transcription', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('single http transcription');
    expect(legacyEnqueued).toEqual([]);
    expect(dictation.metrics()).toMatchObject({
      realtime: false,
      realtimeHedged: true,
      realtimeError: 'realtime_closed',
    });
  });
});

describe('ShowPageVoiceDictation weak-connection hint and immediate release fallback', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  const pcmChunk = (rms: number) => new Int16Array(512).fill(Math.round(rms * 32_767));

  const speakWithClock = async (
    pipeline: VoiceRecordingPipelineOptions,
    ms: number,
    rms = 0.05,
    onTick?: (elapsedMs: number) => void,
  ) => {
    let chunkAcc = 0;
    for (let elapsed = 0; elapsed < ms; elapsed += VOICE_LEVEL_INTERVAL_MS) {
      pipeline.onLevel?.(rms);
      chunkAcc += VOICE_LEVEL_INTERVAL_MS;
      if (chunkAcc >= 96) {
        chunkAcc = 0;
        pipeline.onPcm?.(pcmChunk(rms));
      }
      await vi.advanceTimersByTimeAsync(VOICE_LEVEL_INTERVAL_MS);
      onTick?.(elapsed + VOICE_LEVEL_INTERVAL_MS);
    }
  };

  it('shows weak connection at 3 s on a 15 s pinched line, keeps recording 10 s, sends HTTP immediately on release, and returns once within 3 s of recovery', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const onWeakConnection = vi.fn();
    const onPreviewParts = vi.fn();
    const pipelineAbort = vi.fn();
    const realtimeAbort = vi.fn();
    let resolveHttp!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(() => new Promise<{ text: string; cleanup: 'success' }>((resolve) => {
      resolveHttp = resolve;
    }));
    let pipeline!: VoiceRecordingPipelineOptions;
    let realtimeOptions!: VoiceRealtimeOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
      onWeakConnection,
      onPreviewParts,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        realtimeOptions = options;
        return {
          // Line pinched for 15 s: handshake never finishes and outbound frames back up.
          start: () => new Promise(() => undefined),
          sendPcm: () => { options.onWireSend?.(true); return true; },
          finish: () => new Promise(() => undefined),
          abort: realtimeAbort,
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: pipelineAbort,
          enableProgressiveFallback: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['ten-seconds-of-speech']), { durationMs: 10_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
      newDictationId: () => 'weak-pinch-15s',
    });
    testDictations.add(dictation);
    await dictation.start();

    // Before 3 s: no weak-connection warning yet.
    await speakWithClock(pipeline, 2_880);
    expect(onWeakConnection).not.toHaveBeenCalled();

    // Crossing 3 s: weak-connection notice appears, recording does NOT stop.
    await speakWithClock(pipeline, 320);
    expect(onWeakConnection).toHaveBeenCalledExactlyOnceWith(true);
    expect(pipelineAbort).not.toHaveBeenCalled();

    // Keep speaking to 10 s total and release while the line is still pinched (until 15 s).
    await speakWithClock(pipeline, 6_800);
    dictation.finish();
    await Promise.resolve();
    await Promise.resolve();

    // Ordinary HTTP dictation starts at 0 ms (no 4 s wait).
    expect(finalize).toHaveBeenCalledTimes(1);

    // Late lagging preview after release is ignored.
    realtimeOptions.onPreview?.({ text: '滞后单字', stash: '' });
    expect(onPreviewParts).not.toHaveBeenCalled();

    // Line reopens at 15 s; server responds 1.5 s later (< 3 s).
    await vi.advanceTimersByTimeAsync(6_500);
    const fullSentence = '今天下午三点开会，记得把最新的测试数据带过来。';
    resolveHttp({ text: fullSentence, cleanup: 'success' });
    await expect(dictation.done).resolves.toBe(fullSentence);
    expect(finalize).toHaveBeenCalledTimes(1);
  });

  it('never says weak connection during a 5 s slow cold-start model warmup while wire acks arrive, yet still launches 0 ms HTTP if released before words arrive', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const onWeakConnection = vi.fn();
    let resolveHttp!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(() => new Promise<{ text: string; cleanup: 'success' }>((resolve) => {
      resolveHttp = resolve;
    }));
    let pipeline!: VoiceRecordingPipelineOptions;
    let realtimeOptions!: VoiceRealtimeOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      onWeakConnection,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        realtimeOptions = options;
        return {
          start: async () => undefined,
          sendPcm: () => { options.onWireSend?.(false); return true; },
          finish: () => new Promise(() => undefined),
          abort: vi.fn(),
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['cold-start-slow-model']), { durationMs: 5_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
    });
    testDictations.add(dictation);
    await dictation.start();

    // Server immediately acks start, then acks audio every 1 s while the ASR model warms up for 5 s with 0 words.
    realtimeOptions.onWireEcho?.('ack');
    let nextAckAt = 1_000;
    await speakWithClock(pipeline, 5_000, 0.05, (elapsed) => {
      if (elapsed >= nextAckAt) {
        realtimeOptions.onWireEcho?.('ack');
        nextAckAt += 1_000;
      }
    });
    // Wire stayed healthy the whole time -> ZERO false "weak connection" warning!
    expect(onWeakConnection).not.toHaveBeenCalled();

    // User releases while preview still has not caught up -> 0 ms ordinary HTTP fallback still runs!
    dictation.finish();
    await Promise.resolve();
    expect(finalize).toHaveBeenCalledTimes(1);
    resolveHttp({ text: '冷启动模型慢但线通的整句', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('冷启动模型慢但线通的整句');
  });

  it('shows weak connection at 3 s when wire acks stop mid-stream, launches HTTP at 0 ms on release, and keeps only one winner when both resolve', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const onWeakConnection = vi.fn();
    const onPreviewParts = vi.fn();
    const realtimeAbort = vi.fn();
    let resolveRealtime!: (result: { text: string; cleanup: 'success' }) => void;
    let resolveHttp!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(() => new Promise<{ text: string; cleanup: 'success' }>((resolve) => {
      resolveHttp = resolve;
    }));
    let pipeline!: VoiceRecordingPipelineOptions;
    let realtimeOptions!: VoiceRealtimeOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
      onWeakConnection,
      onPreviewParts,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        realtimeOptions = options;
        return {
          start: async () => undefined,
          sendPcm: () => { options.onWireSend?.(false); return true; },
          finish: () => new Promise((resolve) => { resolveRealtime = resolve; }),
          abort: realtimeAbort,
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          enableProgressiveFallback: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['full-wav']), { durationMs: 5_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
      newDictationId: () => 'weak-mid-stream',
    });
    testDictations.add(dictation);
    await dictation.start();

    // First second has healthy wire acks and live preview.
    realtimeOptions.onWireEcho?.('ack');
    await speakWithClock(pipeline, 960);
    realtimeOptions.onPreview?.({ text: '第一句', stash: '' });
    expect(onPreviewParts).toHaveBeenCalledTimes(1);
    expect(onWeakConnection).not.toHaveBeenCalled();

    // Line freezes mid-stream: 3.2 s of audio sent with ZERO wire acks -> weak connection shows!
    await speakWithClock(pipeline, 3_200);
    expect(onWeakConnection).toHaveBeenCalledExactlyOnceWith(true);

    // Release while realtime is still active -> HTTP starts at 0 ms in parallel!
    dictation.finish();
    await Promise.resolve();
    expect(finalize).toHaveBeenCalledTimes(1);

    // Late preview after release is suppressed.
    realtimeOptions.onPreview?.({ text: '第一句', stash: '滞后' });
    expect(onPreviewParts).toHaveBeenCalledTimes(1);

    // Both HTTP and realtime resolve -> only HTTP winner lands and realtime is aborted.
    resolveHttp({ text: '第一句第二句完整结果', cleanup: 'success' });
    resolveRealtime({ text: '第一句第二句完整结果', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('第一句第二句完整结果');
    expect(realtimeAbort).toHaveBeenCalled();
  });

  it('aborts the 0 ms HTTP fallback when realtime finishes first so only one copy returns', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    let resolveRealtime!: (result: { text: string; cleanup: 'success' }) => void;
    let hedgeSignal: AbortSignal | undefined;
    const finalize = vi.fn((_segments, _input, deps) => {
      hedgeSignal = deps?.signal;
      return new Promise<{ text: string; cleanup: 'success' }>(() => undefined);
    });
    let pipeline!: VoiceRecordingPipelineOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      keep: { target: 'ses_a', intent: 'send' },
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => ({
        start: async () => undefined,
        sendPcm: () => { options.onWireSend?.(false); return true; },
        finish: () => new Promise((resolve) => { resolveRealtime = resolve; }),
        abort: vi.fn(),
      }),
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['full-wav']), { durationMs: 4_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
      newDictationId: () => 'weak-rt-wins',
    });
    testDictations.add(dictation);
    await dictation.start();
    await speakWithClock(pipeline, 3_200);
    dictation.finish();
    await Promise.resolve();
    expect(finalize).toHaveBeenCalledTimes(1);
    expect(hedgeSignal?.aborted).toBe(false);

    resolveRealtime({ text: 'realtime won cleanly', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('realtime won cleanly');
    expect(hedgeSignal?.aborted).toBe(true);
  });

  it('shows weak connection when outbound audio stays backed up for 3 s, clears when buffer drains and wire answers, and never warns on CloudUnavailableError', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const onWeakConnection = vi.fn();
    let backedUp = false;
    let resolveRealtime!: (result: { text: string; cleanup: 'success' }) => void;
    const finalize = vi.fn(async () => ({ text: 'unused http', cleanup: 'success' as const }));
    let pipeline!: VoiceRecordingPipelineOptions;
    let realtimeOptions!: VoiceRealtimeOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      onWeakConnection,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        realtimeOptions = options;
        return {
          start: async () => undefined,
          sendPcm: () => { options.onWireSend?.(backedUp); return true; },
          finish: () => new Promise((resolve) => { resolveRealtime = resolve; }),
          abort: vi.fn(),
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['seg']), { durationMs: 4_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
    });
    testDictations.add(dictation);
    await dictation.start();

    // Even on an older server (only `ready`, no `ack`), outbound buffer stuck > 0 for 3 s trips weak connection.
    realtimeOptions.onReady?.();
    backedUp = true;
    await speakWithClock(pipeline, 3_200, 0.05);
    expect(onWeakConnection).toHaveBeenLastCalledWith(true);

    // Line clears: buffer drains + preview arrives -> weak-connection clears and release skips 0 ms HTTP.
    backedUp = false;
    pipeline.onPcm?.(pcmChunk(0.05));
    realtimeOptions.onPreview?.({ text: '正常恢复', stash: '' });
    expect(onWeakConnection).toHaveBeenLastCalledWith(false);

    dictation.finish();
    await vi.advanceTimersByTimeAsync(500);
    expect(finalize).not.toHaveBeenCalled();
    resolveRealtime({ text: '正常恢复。', cleanup: 'success' });
    await expect(dictation.done).resolves.toBe('正常恢复。');
    expect(finalize).not.toHaveBeenCalled();

    // CloudUnavailableError (unpaired/unsupported) triggers onLiveChange(false) but NOT onWeakConnection.
    const onWeakUnpaired = vi.fn();
    const onLiveUnpaired = vi.fn();
    const d2 = new ShowPageVoiceDictation({
      before: '',
      after: '',
      onWeakConnection: onWeakUnpaired,
      onLiveChange: onLiveUnpaired,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: () => ({
        start: async () => { throw new CloudUnavailableError('not_paired'); },
        sendPcm: () => false,
        finish: async () => ({ text: '', cleanup: 'success' as const }),
        abort: vi.fn(),
      }),
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: () => ({ start: async () => true, abort: vi.fn(), finish: vi.fn() }),
    });
    testDictations.add(d2);
    await d2.start();
    await Promise.resolve();
    expect(onLiveUnpaired).toHaveBeenCalledExactlyOnceWith(false);
    expect(onWeakUnpaired).not.toHaveBeenCalled();
    d2.abort();
  });

  it('never warns or suppresses words during a 5 s pause with a 200 ms cough or noisy room when wire acks stay alive', async () => {
    vi.useFakeTimers();
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const onWeakConnection = vi.fn();
    const onPreviewParts = vi.fn();
    const finalize = vi.fn(async () => ({ text: 'unused http', cleanup: 'success' as const }));
    let pipeline!: VoiceRecordingPipelineOptions;
    let realtimeOptions!: VoiceRealtimeOptions;
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      onWeakConnection,
      onPreviewParts,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => {
        realtimeOptions = options;
        return {
          start: async () => undefined,
          sendPcm: () => { options.onWireSend?.(false); return true; },
          finish: async () => ({ text: '第一句，继续说', cleanup: 'success' as const }),
          abort: vi.fn(),
        };
      },
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['wav']), { durationMs: 8_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
    });
    testDictations.add(dictation);
    await dictation.start();

    realtimeOptions.onWireEcho?.('ack');
    await speakWithClock(pipeline, 960, 0.05);
    realtimeOptions.onPreview?.({ text: '第一句', stash: '' });

    // 5 s pause with a 200 ms cough while server wire acks continue every 1 s -> zero warning, next words show normally.
    let ackDue = 1_000;
    const keepWireAlive = (elapsed: number) => {
      if (elapsed >= ackDue) {
        realtimeOptions.onWireEcho?.('ack');
        ackDue += 1_000;
      }
    };
    await speakWithClock(pipeline, 2_000, 0.004, keepWireAlive);
    ackDue = 1_000;
    await speakWithClock(pipeline, 224, 0.06);
    await speakWithClock(pipeline, 2_800, 0.004, keepWireAlive);
    expect(onWeakConnection).not.toHaveBeenCalled();

    realtimeOptions.onPreview?.({ text: '第一句，继续说', stash: '' });
    expect(onPreviewParts).toHaveBeenLastCalledWith({ text: '第一句，继续说', stash: '' });

    dictation.finish();
    await expect(dictation.done).resolves.toBe('第一句，继续说');
    expect(finalize).not.toHaveBeenCalled();
  });

  it('keeps weak connection silent for 15 s on a healthy realistic WebSocket whose bufferedAmount jumps on send() and drains next turn, and trips/clears when draining stalls and resumes', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });

    // Realistic WebSocket: send() increments bufferedAmount synchronously and drains on the next event-loop turn
    // unless `stalled` is true (mirrors Chromium and WebKit behavior).
    class DrainingSocket {
      readyState = 0;
      bufferedAmount = 0;
      stalled = false;
      private readonly listeners = new Map<string, Set<(event: unknown) => void>>();
      addEventListener(type: string, fn: (event: unknown) => void) {
        const set = this.listeners.get(type) ?? new Set();
        set.add(fn);
        this.listeners.set(type, set);
      }
      removeEventListener(type: string, fn: (event: unknown) => void) {
        this.listeners.get(type)?.delete(fn);
      }
      emit(type: string, event: unknown = {}) {
        for (const fn of [...(this.listeners.get(type) ?? [])]) fn(event);
      }
      open() {
        this.readyState = 1;
        this.emit('open');
      }
      send(data: string) {
        const bytes = data.length;
        this.bufferedAmount += bytes;
        setTimeout(() => {
          if (!this.stalled) this.bufferedAmount = Math.max(0, this.bufferedAmount - bytes);
        }, 0);
        const parsed = JSON.parse(data) as { type?: string };
        if (parsed.type === 'start') {
          setTimeout(() => {
            if (!this.stalled && this.readyState === 1) {
              this.emit('message', { data: JSON.stringify({ type: 'ack' }) });
              this.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
            }
          }, 0);
        } else if (parsed.type === 'finish') {
          setTimeout(() => {
            if (this.readyState === 1) {
              this.emit('message', { data: JSON.stringify({ type: 'final', text: '十五秒好线整句', cleanup: 'success' }) });
            }
          }, 20);
        }
      }
      close() {
        this.readyState = 3;
      }
    }

    try {
      // 1) Healthy line for 15 s (frames every 64 ms, bufferedAmount jumps on send and drains next turn, ack every 1 s):
      //    must NEVER report weak connection and must NOT run HTTP fallback on release.
      const healthySocket = new DrainingSocket();
      const onWeakHealthy = vi.fn();
      const finalizeHealthy = vi.fn(async () => ({ text: 'unused', cleanup: 'success' as const }));
      let healthyPipeline!: VoiceRecordingPipelineOptions;
      const d1 = new ShowPageVoiceDictation({
        before: '',
        after: '',
        onWeakConnection: onWeakHealthy,
      }, {
        getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
        createRealtime: (options) => new VoiceRealtimeSession({
          ...options,
          openSocket: async () => ({ socket: healthySocket as unknown as AvibeWebSocket, capabilities: [] }),
        }),
        createQueue: () => ({ enqueue: async () => undefined }),
        createPipeline: (options) => {
          healthyPipeline = options;
          return {
            start: async () => true,
            abort: vi.fn(),
            finish: () => {
              healthyPipeline.onSegment(new Blob(['15s']), { durationMs: 15_000, final: true });
              healthyPipeline.onStopped('finish', { pendingSegmentCount: 1 });
            },
          };
        },
        finalize: finalizeHealthy,
      });
      testDictations.add(d1);
      await d1.start();
      healthySocket.open();
      await vi.advanceTimersByTimeAsync(10);

      let nextAckAt = 1_000;
      for (let elapsed = 0; elapsed < 15_000; elapsed += 64) {
        healthyPipeline.onLevel?.(0.05);
        healthyPipeline.onPcm?.(new Int16Array(1_024).fill(1_600));
        await vi.advanceTimersByTimeAsync(64);
        if (elapsed + 64 >= nextAckAt) {
          healthySocket.emit('message', { data: JSON.stringify({ type: 'ack' }) });
          healthySocket.emit('message', { data: JSON.stringify({ type: 'preview', text: '一直在说', stash: '' }) });
          nextAckAt += 1_000;
        }
      }
      expect(onWeakHealthy).not.toHaveBeenCalled();

      d1.finish();
      await vi.advanceTimersByTimeAsync(50);
      await expect(d1.done).resolves.toBe('十五秒好线整句');
      expect(finalizeHealthy).not.toHaveBeenCalled();

      // 2) Stalled draining (bufferedAmount stays > 0 for 3 s even while acks are stopped/present):
      //    weak connection fires at 3 s, then clears once bufferedAmount drains and ack resumes.
      const stalledSocket = new DrainingSocket();
      const onWeakStalled = vi.fn();
      let stalledPipeline!: VoiceRecordingPipelineOptions;
      const d2 = new ShowPageVoiceDictation({
        before: '',
        after: '',
        onWeakConnection: onWeakStalled,
      }, {
        getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
        createRealtime: (options) => new VoiceRealtimeSession({
          ...options,
          openSocket: async () => ({ socket: stalledSocket as unknown as AvibeWebSocket, capabilities: [] }),
        }),
        createQueue: () => ({ enqueue: async () => undefined }),
        createPipeline: (options) => {
          stalledPipeline = options;
          return { start: async () => true, abort: vi.fn(), finish: vi.fn() };
        },
      });
      testDictations.add(d2);
      await d2.start();
      stalledSocket.open();
      await vi.advanceTimersByTimeAsync(10);

      // Freeze draining: bufferedAmount climbs on every frame and never drains to 0.
      stalledSocket.stalled = true;
      for (let elapsed = 0; elapsed < 3_200; elapsed += 64) {
        stalledPipeline.onLevel?.(0.05);
        stalledPipeline.onPcm?.(new Int16Array(1_024).fill(1_600));
        await vi.advanceTimersByTimeAsync(64);
      }
      expect(stalledSocket.bufferedAmount).toBeGreaterThan(0);
      expect(onWeakStalled).toHaveBeenLastCalledWith(true);

      // Unfreeze draining and deliver a fresh ack -> notice clears cleanly.
      stalledSocket.stalled = false;
      stalledSocket.bufferedAmount = 0;
      stalledSocket.emit('message', { data: JSON.stringify({ type: 'ack' }) });
      stalledPipeline.onPcm?.(new Int16Array(1_024).fill(1_600));
      await vi.advanceTimersByTimeAsync(64);
      expect(onWeakStalled).toHaveBeenLastCalledWith(false);
      d2.abort();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('never shows weak connection when a standby socket returns model_quota_exhausted and falls through to surface the exact HTTP 429 failure', async () => {
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    const onWeakConnection = vi.fn();
    const onLiveChange = vi.fn();
    const quotaError = new VoiceTranscriptionError('failed', { status: 429 });
    const finalize = vi.fn(async () => { throw quotaError; });
    let pipeline!: VoiceRecordingPipelineOptions;
    let standbyListeners = new Map<string, Set<(event: unknown) => void>>();
    const standbySocket = {
      readyState: 1,
      bufferedAmount: 0,
      sent: [] as string[],
      addEventListener(type: string, listener: (event: unknown) => void) {
        const set = standbyListeners.get(type) ?? new Set();
        set.add(listener);
        standbyListeners.set(type, set);
      },
      removeEventListener(type: string, listener: (event: unknown) => void) {
        standbyListeners.get(type)?.delete(listener);
      },
      send(data: string) {
        this.sent.push(data);
        if (JSON.parse(data).type === 'start') {
          queueMicrotask(() => {
            for (const listener of standbyListeners.get('message') ?? []) {
              listener({ data: JSON.stringify({ type: 'error', code: 'model_quota_exhausted' }) });
            }
          });
        }
      },
      close() {
        this.readyState = 3;
      },
    };
    const dictation = new ShowPageVoiceDictation({
      before: '',
      after: '',
      onWeakConnection,
      onLiveChange,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createRealtime: (options) => new VoiceRealtimeSession({
        ...options,
        openSocket: vi.fn(),
        takeStandby: () => ({
          connection: { socket: standbySocket as unknown as AvibeWebSocket, capabilities: [] },
          alreadyOpen: true,
          openedAt: Date.now(),
        }),
      }),
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          enableProgressiveFallback: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['speech']), { durationMs: 2_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
    });
    testDictations.add(dictation);
    await dictation.start();
    await vi.waitFor(() => expect(onLiveChange).toHaveBeenCalledWith(false));
    expect(onWeakConnection).not.toHaveBeenCalled();

    dictation.finish();
    await expect(dictation.done).rejects.toBe(quotaError);
    expect(onWeakConnection).not.toHaveBeenCalled();
    standbyListeners = new Map();
  });
});
