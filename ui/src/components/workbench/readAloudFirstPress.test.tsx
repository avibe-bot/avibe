// @vitest-environment jsdom
// The press on 「念出来」 that comes before the part that reads (`lib/readAloudPart.ts`), which no first screen loads.
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchMessage } from '../../context/ApiContext';

const net = vi.hoisted(() => ({ fetch: vi.fn() }));
vi.mock('../../lib/apiFetch', () => ({ apiFetch: net.fetch }));
vi.mock('../../lib/avibeFetch', () => ({ primeCloudToken: vi.fn() }));

/** A phone's player: it starts in a tap, and later only if a tap has opened it once. */
class Player {
  static all: Player[] = [];
  static inTap = false;
  src = '';
  loop = false;
  ended = false;
  paused = true;
  opened = false;
  log: [string, boolean][] = [];
  onended: (() => void) | null = null;
  onpause: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor() { Player.all.push(this); }
  play() {
    if (Player.inTap) this.opened = true;
    this.log.push([this.src, this.opened]);
    if (!this.opened) return Promise.reject(new DOMException('no tap', 'NotAllowedError'));
    this.paused = false;
    return Promise.resolve();
  }
  pause() { if (!this.paused) { this.paused = true; this.onpause?.(); } }
}
const player = () => Player.all.at(-1)!;
const settle = () => act(async () => { for (let i = 0; i < 20; i += 1) await new Promise((next) => { setTimeout(next, 0); }); });
const WORDS = { id: 'm', session_id: 's', author: 'agent', type: 'result', platform: 'avibe', text: '你好。' } as WorkbenchMessage;

let arrive: () => void;
let refuse: (error: Error) => void;
let tries: number;
let asked: string[];
let aloud: typeof import('../../lib/readAloud');
let voice: typeof import('../../lib/voiceRuntimeCore');
let sound: typeof import('../../lib/oneSound');
let now: () => string | null;
/** From here on the part is on its way, until `arrive` or `refuse`. Registered anew each time: a mock is kept otherwise. */
const partComesLater = () => {
  const gate = new Promise<void>((resolve, reject) => { arrive = resolve; refuse = reject; });
  gate.catch(() => undefined);
  vi.doMock('../../lib/readAloudPart', async (importOriginal) => {
    tries += 1;
    await gate;
    return importOriginal();
  });
};
/** What the press does once its part is here, or could not come. Loading the real file takes as long as it takes, so this waits
 *  for that very load and not for some ticks; the press has been waiting for it longer, so it goes first. */
const partIsHere = async () => {
  const load = aloud.loadReadAloud();
  arrive();
  await act(() => load);
  await settle();
};
const partIsRefused = async (error: Error) => {
  const load = aloud.loadReadAloud();
  refuse(error);
  await act(() => load.catch(() => undefined));
  await settle();
};
const tap = () => act(() => { Player.inTap = true; aloud.readAloud('s', WORDS); Player.inTap = false; });

beforeEach(async () => {
  asked = [];
  tries = 0;
  Player.all = [];
  Player.inTap = false;
  vi.stubGlobal('Audio', Player);
  let blobs = 0;
  vi.spyOn(URL, 'createObjectURL').mockImplementation((blob) => ((blob as Blob).type === 'audio/mpeg' ? 'blob:silence' : `blob:${blobs++}`));
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  net.fetch.mockReset().mockImplementation(async (path: string) => {
    if (path === '/api/asr/status') return { ok: true, json: async () => ({ available: true, consent: 'granted', read_aloud: true }) };
    asked.push(path);
    return { ok: true, blob: async () => new Blob(['x']), headers: new Headers({ 'X-Aloud-Pieces': '1' }) };
  });
  vi.resetModules();
  partComesLater();
  aloud = await import('../../lib/readAloud');
  voice = await import('../../lib/voiceRuntimeCore');
  sound = await import('../../lib/oneSound');
  (await import('../../lib/voiceConsent')).noteVoiceStatus({ available: true, consent: 'granted', read_aloud: true });
  const { result } = renderHook(() => aloud.useAloud('m'));
  now = () => result.current.phase ?? result.current.trouble?.why ?? null;
});
afterEach(() => {
  act(() => aloud.stopAloud());
  arrive();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('a press before the part that reads is here', () => {
  it('opens the player in the tap itself, shows that it waits, and sounds once the part has come', async () => {
    tap();
    // Before anything is waited for: a phone counts only this moment as his touch.
    expect([player().log, player().loop, now()]).toEqual([[['blob:silence', true]], true, 'waiting']);
    await settle();
    expect([now(), asked]).toEqual(['waiting', []]);
    await partIsHere();
    expect([now(), asked.length, Player.all.length]).toEqual(['speaking', 1, 1]);
    expect(player().log.at(-1)).toEqual(['blob:0', true]);
  });

  it('fetches the part once, for the idle page and for the press', async () => {
    void aloud.loadReadAloud();
    tap();
    await partIsHere();
    expect([tries, now()]).toEqual([1, 'speaking']);
  });

  it.each<[string, () => void]>([
    ['a stop', () => aloud.stopAloud()],
    ['another sound of the page', () => sound.takeSound(vi.fn())],
    ['the microphone', () => voice.claimVoiceCapture(() => {}).release()],
    ['a film or a recording in a message, by its own button', () => {
      const film = document.body.appendChild(document.createElement('audio'));
      film.dispatchEvent(new Event('play'));
      film.remove();
    }],
  ])('%s meanwhile ends it: nothing is asked for and nothing sounds when the part comes', async (_what, ends) => {
    tap();
    act(ends);
    expect([now(), player().paused]).toEqual([null, true]);
    await partIsHere();
    expect([now(), asked, player().log.length]).toEqual([null, [], 1]);
  });

  it('says so where the part cannot be loaded, and the next press tries again', async () => {
    tap();
    await partIsRefused(new TypeError('Failed to fetch dynamically imported module'));
    expect([now(), player().paused, asked]).toEqual(['failed', true, []]);
    partComesLater();
    tap();
    await partIsHere();
    expect([now(), asked.length, tries]).toEqual(['speaking', 1, 2]);
  });

  it('opens nothing beside a recording that goes on, and says why once it can', async () => {
    const take = voice.claimVoiceCapture(() => {});
    tap();
    expect(Player.all).toHaveLength(0);
    await partIsHere();
    expect([now(), asked]).toEqual(['recording', []]);
    take.release();
  });
});
