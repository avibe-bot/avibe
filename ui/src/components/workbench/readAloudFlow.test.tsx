// @vitest-environment jsdom
// A message read aloud from the first bit of sound on, where the browser can: what goes into the player and when, what it asks
// for, what ends it, and when it goes back to whole pieces (`readAloud.test.tsx`).
import { act } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchMessage } from '../../context/ApiContext';

const net = vi.hoisted(() => ({ fetch: vi.fn() }));
vi.mock('../../lib/apiFetch', () => ({ apiFetch: net.fetch }));
vi.mock('../../lib/avibeFetch', () => ({ primeCloudToken: vi.fn() }));

/** The source a browser lets the page fill: one byte is a second of sound. */
class Source extends EventTarget {
  static all: Source[] = [];
  static refuses = false;
  static shut = false;
  static isTypeSupported = (type: string) => type === 'audio/mpeg';
  readyState = 'closed';
  got: number[] = [];
  constructor() { super(); Source.all.push(this); }
  addSourceBuffer() {
    const buffer = {
      onupdateend: null as (() => void) | null,
      onerror: null as (() => void) | null,
      appendBuffer: (mp3: Uint8Array) => {
        if (Source.refuses) throw new DOMException('no', 'InvalidStateError');
        this.got.push(...mp3);
        queueMicrotask(() => buffer.onupdateend?.());
      },
    };
    return buffer;
  }
  open() { this.readyState = 'open'; this.dispatchEvent(new Event('sourceopen')); }
  endOfStream() { this.readyState = 'ended'; }
}
const source = () => Source.all.at(-1)!;
class Player extends EventTarget {
  static all: Player[] = [];
  static locked = false;
  static played: string[] = [];
  src = '';
  loop = false;
  ended = false;
  paused = true;
  error: object | null = null;
  currentTime = 0;
  onended: (() => void) | null = null;
  onpause: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onwaiting: (() => void) | null = null;
  onplaying: (() => void) | null = null;
  begin = () => {};
  refuse = () => {};
  constructor() { super(); Player.all.push(this); }
  get buffered() { const { length } = source().got; return { length: length ? 1 : 0, end: () => length }; }
  play() {
    this.paused = false;
    this.ended = false;
    Player.played.push(this.src);
    if (this.src !== 'blob:flow') {
      this.error = null;
      return Promise.resolve();
    }
    if (Player.locked) return Promise.reject(new DOMException('no tap', 'NotAllowedError'));
    if (!Source.shut) queueMicrotask(() => source().open());
    return new Promise<void>((resolve, reject) => {
      this.begin = resolve;
      this.refuse = () => reject(new DOMException('no', 'NotSupportedError'));
    });
  }
  pause() { if (!this.paused) { this.paused = true; this.onpause?.(); } }
}
const player = () => Player.all.at(-1)!;
const settle = () => act(async () => { for (let i = 0; i < 40; i += 1) await Promise.resolve(); });
/** It has sounded up to there. */
const heardTo = async (second: number) => {
  player().currentTime = second;
  player().dispatchEvent(new Event('timeupdate'));
  if (source().readyState === 'ended' && second >= source().got.length) {
    player().ended = true;
    player().dispatchEvent(new Event('ended'));
  }
  await settle();
};

const WORDS = { id: 'm', session_id: 's', author: 'agent', type: 'result', platform: 'avibe', text: '你好。' } as WorkbenchMessage;
const event = (name: string, data: object) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
const sound = (...seconds: number[]) => event('audio', { seq: 0, mp3_b64: btoa(String.fromCharCode(...seconds)) });
const DONE = event('done', { total_bytes: 1 });
/** One answer of the host, written while it is read. */
const flowing = (count = 1) => {
  let out!: ReadableStreamDefaultController<Uint8Array>;
  const state = { left: false };
  const body = new ReadableStream<Uint8Array>({ start: (controller) => { out = controller; }, cancel: () => { state.left = true; } });
  const answer = new Response(body, { headers: { 'Content-Type': 'text/event-stream; profile=avibe-speech-v1', 'X-Aloud-Pieces': String(count) } });
  return { answer, state, send: async (text: string) => { out.enqueue(new TextEncoder().encode(text)); await settle(); }, close: async () => { out.close(); await settle(); } };
};
const whole = (type: string, count = 1, ...seconds: number[]) =>
  new Response(Uint8Array.from(seconds), { headers: { 'Content-Type': type, 'X-Aloud-Pieces': String(count) } });

let asked: object[];
let cut: number;
let answers: (Response | Promise<Response>)[];
let aloud: typeof import('../../lib/readAloud');
let phase: () => string | null;

beforeEach(async () => {
  asked = [];
  cut = 0;
  Source.all = [];
  Source.refuses = false;
  Source.shut = false;
  Player.all = [];
  Player.locked = false;
  Player.played = [];
  vi.stubGlobal('Audio', Player);
  vi.stubGlobal('ManagedMediaSource', Source);
  let blobs = 0;
  vi.spyOn(URL, 'createObjectURL').mockImplementation((what) => (what instanceof Source ? 'blob:flow' : (what as Blob).type === 'audio/mpeg' && !blobs++ ? 'blob:first' : `blob:${blobs}`));
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  net.fetch.mockReset().mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/asr/status') return Response.json({ available: true, consent: 'granted', read_aloud: true });
    expect(path).toBe('/api/sessions/s/messages/m/aloud');
    asked.push(JSON.parse(init!.body as string));
    init!.signal!.addEventListener('abort', () => { cut += 1; });
    return answers.shift()!;
  });
  // Fresh each time: whether the player can is kept as long as the page stands.
  vi.resetModules();
  aloud = await import('../../lib/readAloud');
  await aloud.loadReadAloud();
  (await import('../../lib/voiceConsent')).noteVoiceStatus({ available: true, consent: 'granted', read_aloud: true });
  const { renderHook } = await import('@testing-library/react');
  const { result } = renderHook(() => aloud.useAloud('m'));
  phase = () => result.current.phase ?? result.current.trouble?.why ?? null;
});
afterEach(() => {
  act(() => aloud.stopAloud());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
const press = async () => {
  act(() => aloud.readAloud('s', WORDS));
  await settle();
};

describe('from the first bit of sound on', () => {
  it('plays what has come while the rest is still being made, and one piece after the other in one player', async () => {
    const [first, second] = [flowing(2), flowing(2)];
    answers = [first.answer, second.answer];
    await press();
    expect([phase(), asked, Player.played]).toEqual(['waiting', [{ piece: 0, stream: true }], ['blob:flow']]);
    // Cut anywhere, also inside an event.
    const [head, tail] = [sound(1, 2).slice(0, 25), sound(1, 2).slice(25)];
    await first.send(head);
    expect(source().got).toEqual([]);
    await first.send(tail);
    expect(source().got).toEqual([1, 2]);
    player().begin();
    await settle();
    expect(phase()).toBe('speaking');
    await first.send(sound(3, 4, 5, 6, 7, 8) + DONE);
    expect(source().got).toEqual([1, 2, 3, 4, 5, 6, 7, 8]);
    // The next one only when five seconds are left.
    await heardTo(3);
    expect(asked).toHaveLength(1);
    await heardTo(3.5);
    expect(asked).toEqual([{ piece: 0, stream: true }, { piece: 1, stream: true }]);
    await second.send(sound(9, 10) + DONE);
    expect([source().got.length, Source.all.length, Player.all.length, Player.played.length]).toEqual([10, 1, 1, 1]);
    expect(source().readyState).toBe('ended');
    await heardTo(9.9);
    expect(phase()).toBe('speaking');
    await heardTo(10);
    expect([phase(), asked.length]).toEqual([null, 2]);
  });

  it('after a stop nothing more is asked for, and what is still being made is broken off', async () => {
    const first = flowing(2);
    answers = [first.answer];
    await press();
    await first.send(sound(1, 2, 3));
    player().begin();
    await settle();
    act(() => aloud.stopAloud());
    await first.send(sound(4));
    await heardTo(3);
    expect([phase(), player().paused, cut, source().got.length, asked.length, first.state.left]).toEqual([null, true, 1, 3, 1, true]);
  });

  it('where the next sound is late, the sign waits again, but not for a breath', async () => {
    const first = flowing();
    answers = [first.answer];
    await press();
    await first.send(sound(1, 2, 3));
    player().begin();
    await settle();
    vi.useFakeTimers();
    act(() => { player().onwaiting?.(); vi.advanceTimersByTime(400); player().onplaying?.(); vi.advanceTimersByTime(1000); });
    expect(phase()).toBe('speaking');
    act(() => { player().onwaiting?.(); vi.advanceTimersByTime(600); });
    expect(phase()).toBe('waiting');
    act(() => player().onplaying?.());
    expect(phase()).toBe('speaking');
    act(() => { player().onwaiting?.(); aloud.stopAloud(); vi.advanceTimersByTime(1000); });
    vi.useRealTimers();
    expect([phase(), asked.length]).toEqual([null, 1]);
  });

  it('asks for the next piece also where the clock is silent, as on a locked phone, once nothing is left to sound', async () => {
    const [first, second] = [flowing(2), flowing(2)];
    answers = [first.answer, second.answer];
    await press();
    await first.send(sound(1, 2, 3, 4, 5, 6, 7, 8) + DONE);
    player().begin();
    await settle();
    player().currentTime = 8;
    player().dispatchEvent(new Event('waiting'));
    await settle();
    expect(asked).toHaveLength(2);
  });

  it('keeps nothing of a source that a stop was quicker than', async () => {
    Source.shut = true;
    const first = flowing();
    answers = [first.answer];
    await press();
    await first.send(sound(1));
    expect(URL.revokeObjectURL).not.toHaveBeenCalledWith('blob:flow');
    act(() => aloud.stopAloud());
    await settle();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:flow');
    // The reading itself is over too, not waiting for a source that never opens.
    expect(first.state.left).toBe(true);
  });

  it('a call, or the button of a headset, ends it', async () => {
    const first = flowing();
    answers = [first.answer];
    await press();
    await first.send(sound(1, 2, 3));
    player().begin();
    await settle();
    act(() => player().pause());
    expect(phase()).toBeNull();
  });

  it.each([
    ['it says so', async (piece: ReturnType<typeof flowing>) => piece.send(event('abort', { code: 'upstream_error' }))],
    ['it just ends', async (piece: ReturnType<typeof flowing>) => piece.close()],
  ])('a piece that breaks off is heard as far as it came, then the corner says that it failed (%s)', async (_how, breaks) => {
    const first = flowing(3);
    answers = [first.answer];
    await press();
    await first.send(sound(1, 2, 3));
    player().begin();
    await settle();
    await breaks(first);
    expect(phase()).toBe('speaking');
    await heardTo(3);
    expect([phase(), asked.length]).toEqual(['failed', 1]);
  });

  it('a refusal says why, at once where nothing has sounded, else after what is here', async () => {
    const usedUp = () => Response.json({ code: 'voice_used_up', again_on: '2027-01-01' }, { status: 429 });
    answers = [usedUp()];
    await press();
    expect(phase()).toBe('usedUp');
    const first = flowing(2);
    answers = [first.answer, usedUp()];
    await press();
    await first.send(sound(1, 2, 3) + DONE);
    player().begin();
    await settle();
    expect([phase(), asked.length]).toEqual(['speaking', 3]);
    await heardTo(3);
    expect(phase()).toBe('usedUp');
  });

  it('takes a piece that comes in one, where avibe.bot does not stream', async () => {
    answers = [whole('audio/mpeg', 1, 1, 2, 3)];
    await press();
    expect(source().got).toEqual([1, 2, 3]);
    player().begin();
    await settle();
    await heardTo(3);
    expect([phase(), Player.played]).toEqual([null, ['blob:flow']]);
  });
});

describe('back to whole pieces, before anything has sounded', () => {
  it.each<[string, () => void]>([
    ['the phone does not let it begin', () => { Player.locked = true; answers = [flowing().answer]; }],
  ])('%s: in the same tap, and from then on', async (_why, given) => {
    given();
    answers.push(whole('audio/wav', 1, 1), whole('audio/wav', 1, 1));
    await press();
    expect([phase(), asked.at(-1)]).toEqual(['speaking', { piece: 0 }]);
    player().onended?.();
    await settle();
    expect(phase()).toBeNull();
    const before = Source.all.length;
    await press();
    expect([phase(), asked.at(-1), Source.all.length]).toEqual(['speaking', { piece: 0 }, before]);
  });

  it.each<[string, () => void]>([
    ['the sound is WAV', () => { answers = [whole('audio/wav', 2, 1)]; }],
    ['the player takes nothing', () => { Source.refuses = true; answers = [whole('audio/mpeg', 2, 1)]; }],
  ])('%s: the piece that has come is played, not asked for again, and the next is cut as it was', async (_why, given) => {
    given();
    answers.push(whole('audio/wav', 2, 1), whole('audio/wav', 1, 1));
    await press();
    const [first, next] = [{ piece: 0, stream: true }, { piece: 1, stream: true }];
    expect([phase(), asked]).toEqual(['speaking', [first, next]]);
    player().onended?.();
    await settle();
    expect(phase()).toBe('speaking');
    player().onended?.();
    await settle();
    expect([phase(), asked.length]).toEqual([null, 2]);
    // From then on in small pieces from the start, which are here sooner.
    await press();
    expect([phase(), asked.at(-1)]).toEqual(['speaking', { piece: 0 }]);
  });

  it.each<[string, number[], () => void]>([
    ['refuses the start late, all of it here', [1, 2], () => player().refuse()],
    ['refuses the start late, the next piece not asked for yet', [1, 2, 3, 4, 5, 6, 7], () => player().refuse()],
    ['cannot decode it', [1, 2], () => { player().error = { code: 3 }; player().dispatchEvent(new Event('error')); player().refuse(); }],
    ['says only that it cannot decode it', [1, 2], () => { player().error = { code: 3 }; player().dispatchEvent(new Event('error')); }],
  ])('the player %s', async (_how, seconds, fails) => {
    const first = flowing(seconds.length > 5 ? 2 : 1);
    answers = [first.answer, whole('audio/mpeg', 1, 1)];
    await press();
    await first.send(sound(...seconds) + DONE);
    expect([phase(), asked.length]).toEqual(['waiting', 1]);
    fails();
    await settle();
    expect([phase(), asked]).toEqual(['speaking', [{ piece: 0, stream: true }, { piece: 0 }]]);
  });

  it('a browser that cannot fill a source asks for whole pieces from the start', async () => {
    vi.stubGlobal('ManagedMediaSource', { isTypeSupported: () => false });
    answers = [whole('audio/mpeg', 1, 1)];
    await press();
    expect([phase(), asked, Source.all]).toEqual(['speaking', [{ piece: 0 }], []]);
  });
});
