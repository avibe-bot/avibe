// A partner's message read aloud (「念出来」; ui/design: chat/read-aloud/*), one at a time. The bar of a message, the small
// buttons beside it and the mark on its corner all look here. The host cuts the message into pieces and speaks them
// (`core/read_aloud.py`); this page asks for the first at the tap and for each next one while the one before it plays, so
// that after a stop nothing more is asked for. Where the browser can, it plays a piece while it is still being made.
import { useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '../context/ApiContext';
import { apiFetch } from './apiFetch';
import { leaveSound, takeSound } from './oneSound';
import { openSoundFlow, soundsOf, type SoundFlow } from './soundFlow';
import { isAnyVoiceCaptureActive } from './voiceRuntimeLoader';
import {
  askVoiceConsent,
  knownVoiceConsent,
  readAloudOffered,
  refreshVoiceConsent,
  subscribeVoiceConsent,
  voiceConsentAsking,
} from './voiceConsent';

/** Between the tap and the first sound, or where the next sound is late, and while it sounds. */
export type AloudPhase = 'waiting' | 'speaking';
/** Why it could not: this month's part is used up (until `again`, a day), he is speaking himself, nothing in it can
 *  be said, or it did not come. */
export type AloudTrouble = { why: 'usedUp'; again: string } | { why: 'recording' | 'nothing' | 'failed' };

/** How long the line that says why it could not stands there before it goes by itself. */
const SAID_MS = 4000;
/** With so much of the message left to sound, the next piece is asked for: soon enough to be there in time, and late enough
 *  that a stop has not asked for much that nobody hears. */
const AHEAD_SECONDS = 5;
/** A silence longer than this, because the voice is still being made, is shown as the waiting it is. */
const SILENCE_MS = 500;

let reading: { id: string; phase: AloudPhase } | null = null;
let said: { id: string; trouble: AloudTrouble } | null = null;
let saidTimer: number | undefined;
/** Which tap the work belongs to: what an earlier one still has under way ends nothing here. */
let turn = 0;
let asked: AbortController | null = null;
const listeners = new Set<() => void>();
const told = () => listeners.forEach((each) => each());
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

// ----- The player -----

/** A third of a second of nothing. MP3, as the pieces are: under Apple's Lockdown Mode a player refuses WAV. */
const NOTHING = '//MUxAAAAANIAAAAAExBTUU0LjBVVVVV//MUxAsAAANIAAAAAFVVVVVVVVVVVVVV//MUxBYAAANIAAAAAFVVVVVVVVVVVVVV//MUxCEA'
  + 'AANIAAAAAFVVVVVVVVVVVVVV//MUxCwAAANIAAAAAFVVVVVVVVVVVVVV//MUxDcAAANIAAAAAFVVVVVVVVVVVVVV//MUxEIAAANIAAAA'
  + 'AFVVVVVVVVVVVVVV//MUxE0AAANIAAAAAFVVVVVVVVVVVVVV//MUxFgAAANIAAAAAFVVVVVVVVVVVVVV//MUxGMAAANIAAAAAFVVVVVV'
  + 'VVVVVVVV//MUxG4AAANIAAAAAFVVVVVVVVVVVVVV//MUxHkAAANIAAAAAFVVVVVVVVVVVVVV//MUxIQAAANIAAAAAFVVVVVVVVVVVVVV';
const nothing = () => URL.createObjectURL(new Blob([Uint8Array.from(atob(NOTHING), (byte) => byte.charCodeAt(0))], { type: 'audio/mpeg' }));
let silence: string | null = null;

// One element for every piece. A phone lets a sound out a second after the tap only from a player that the tap itself has
// opened: so it opens on nothing, which it goes on playing until the first piece is there, and between two pieces.
let player: HTMLAudioElement | null = null;
/** A phone that refused the later start all the same: the piece is kept, and the next tap plays it at once. */
let kept: Kept | null = null;
/** Ends the piece that plays, for a stop: what waited for its end goes on, sees that it is over and tidies up. */
let endPiece: (() => void) | null = null;

function playNothing(): void {
  player ??= new Audio();
  player.onended = null;
  player.onpause = null;
  player.loop = true;
  player.src = silence ??= nothing();
  void player.play().catch(() => undefined);
}

/** Plays one piece to its end. What pauses it from outside, a call or the button of a headset, ends the reading. */
function playPiece(piece: Piece, began: () => void): Promise<void> {
  const sound = player!;
  return new Promise((resolve, reject) => {
    let stopped = false;
    endPiece = () => {
      stopped = true;
      resolve();
    };
    sound.loop = false;
    sound.src = piece.url;
    sound.onended = () => resolve();
    sound.onerror = () => reject(new Error('unplayable'));
    sound.play().then(() => {
      // A stop came before the sound did: the player may be another reading's by now.
      if (stopped) return;
      began();
      sound.onpause = () => {
        if (!sound.ended) stopAloud();
      };
    }, reject);
  });
}

// ----- The pieces -----

type Piece = { url: string; count: number };
/** The n-th piece of a message, which the phone would not start. */
type Kept = { id: string; n: number; piece: Piece };
/** A piece asked for, and the piece itself as soon as it is here. */
type Coming = { answer: Promise<Piece>; here: Piece | null };
class Refused extends Error {
  readonly trouble: AloudTrouble | 'ask';
  constructor(trouble: AloudTrouble | 'ask') {
    super('refused');
    this.trouble = trouble;
  }
}

/** `stream`: as it is being made, where the host has it so; the answer's type says which. */
async function ask(room: string, id: string, piece: number, signal: AbortSignal, stream = false): Promise<Response> {
  const answer = await apiFetch(`/api/sessions/${encodeURIComponent(room)}/messages/${encodeURIComponent(id)}/aloud`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(stream ? { piece, stream } : { piece }),
    signal,
  });
  if (!answer.ok) {
    const body = (await answer.json().catch(() => null)) as { code?: string; again_on?: string } | null;
    if (body?.code === 'voice_consent_required') throw new Refused('ask');
    if (body?.code === 'voice_used_up') throw new Refused({ why: 'usedUp', again: body.again_on ?? '' });
    throw new Refused({ why: body?.code === 'nothing_to_read' ? 'nothing' : 'failed' });
  }
  return answer;
}
const countOf = (answer: Response) => Number(answer.headers.get('X-Aloud-Pieces')) || 1;

async function askFor(room: string, id: string, n: number, signal: AbortSignal): Promise<Piece> {
  const answer = await ask(room, id, n, signal);
  return { url: URL.createObjectURL(await answer.blob()), count: countOf(answer) };
}

// ----- Reading -----

/** A film or a recording of the page begins to sound. (The player itself stands in no document.) */
const anotherPlays = (event: Event) => {
  if (event.target instanceof HTMLMediaElement && !event.target.muted) stopAloud();
};

export function stopAloud(): void {
  turn += 1;
  asked?.abort();
  asked = null;
  leaveSound(stopAloud);
  document.removeEventListener('play', anotherPlays, true);
  if (player) {
    player.onended = null;
    player.onpause = null;
    player.onerror = null;
    player.onwaiting = null;
    player.onplaying = null;
    player.pause();
  }
  endPiece?.();
  endPiece = null;
  if (!reading) return;
  reading = null;
  told();
}

function cannot(id: string, trouble: AloudTrouble): void {
  stopAloud();
  said = { id, trouble };
  told();
  window.clearTimeout(saidTimer);
  saidTimer = window.setTimeout(() => {
    said = null;
    told();
  }, SAID_MS);
}

/** Puts the question about voice up, and reads after a yes, unless something else was pressed meanwhile. */
function askThenRead(room: string, message: WorkbenchMessage): void {
  const mine = turn;
  askVoiceConsent();
  const settle = () => {
    if (voiceConsentAsking()) return;
    leave();
    if (turn === mine && knownVoiceConsent() === 'granted') readAloud(room, message);
  };
  const leave = subscribeVoiceConsent(settle);
  settle();
}

/** Must run in the tap itself: see `player`. Without a yes to voice, never given or refused, it asks first and reads after one,
 *  as a press on the microphone does. */
export function readAloud(room: string, message: WorkbenchMessage): void {
  stopAloud();
  // A recording that goes on would hear it, and he would find the partner's words among his own.
  if (isAnyVoiceCaptureActive()) {
    cannot(message.id, { why: 'recording' });
    return;
  }
  if (knownVoiceConsent() !== 'granted') {
    // This tap opens the player, the yes comes later: once played in a tap, an element may sound from then on.
    playNothing();
    player!.pause();
    askThenRead(room, message);
    return;
  }
  takeSound(stopAloud);
  // Another sound of the page, a film or a recording in a message, gives way too.
  document.querySelectorAll<HTMLMediaElement>('audio, video').forEach((each) => {
    if (!each.paused && !each.muted) each.pause();
  });
  document.addEventListener('play', anotherPlays, true);
  window.clearTimeout(saidTimer);
  said = null;
  const mine = turn;
  const { id } = message;
  const first = kept?.id === id ? kept : null;
  if (kept && !first) URL.revokeObjectURL(kept.piece.url);
  kept = null;
  const flow = first || !flows ? null : openSoundFlow(player ??= new Audio());
  if (!first && !flow) playNothing();
  reading = { id, phase: 'waiting' };
  told();
  void (flow ? readFlowing(room, message, mine, flow) : read(room, message, mine, first));
}

function inPhase(id: string, phase: AloudPhase): void {
  if (reading?.phase === phase) return;
  reading = { id, phase };
  told();
}

/** Whether the player of this page plays a sound while it is being made, as far as it has been tried. */
let flows = true;

/** From the first bit of sound on: every piece goes into the same source as it comes, so nothing stands between two. */
async function readFlowing(room: string, message: WorkbenchMessage, mine: number, flow: SoundFlow): Promise<void> {
  const { id } = message;
  const sound = player!;
  const over = () => turn !== mine;
  /** Ends with a stop, and where the player cannot go on: then nothing of it is asked for, waited for or kept. */
  const cut = (asked = new AbortController());
  cut.signal.addEventListener('abort', flow.close);
  /** Waits until less than that is left to sound; for 0 until its very end, which the clock reaches before the ear does.
   *  A locked phone may stop the clock: there `waiting` says that nothing is left. */
  const downTo = (seconds: number) => new Promise<void>((resolve) => {
    const signs = ['timeupdate', 'waiting', 'ended', 'error'];
    const look = () => {
      if (!cut.signal.aborted && !sound.ended && !sound.error && flow.left() >= seconds) return;
      signs.forEach((each) => sound.removeEventListener(each, look));
      cut.signal.removeEventListener('abort', look);
      resolve();
    };
    signs.forEach((each) => sound.addEventListener(each, look));
    cut.signal.addEventListener('abort', look);
    look();
  });
  const toTheEnd = async () => {
    flow.end();
    if (flow.left() > 0) await downTo(0);
  };
  let n = 0;
  let heard = false;
  /** The player itself cannot: it refused the start or what it was given, or the sound is not MP3. */
  let refused = false;
  const unplayable = () => refused || Boolean(sound.error);
  flow.began.then(() => {
    if (over()) return;
    heard = true;
    inPhase(id, 'speaking');
    let late: number | undefined;
    sound.onwaiting = () => {
      window.clearTimeout(late);
      late = window.setTimeout(() => {
        if (!over()) inPhase(id, 'waiting');
      }, SILENCE_MS);
    };
    sound.onplaying = () => {
      window.clearTimeout(late);
      if (!over()) inPhase(id, 'speaking');
    };
    sound.onpause = () => {
      if (!sound.ended) stopAloud();
    };
  }, () => {
    refused = true;
    if (!over()) cut.abort();
  });
  try {
    for (let count = 1; n < count; n += 1) {
      if (n > 0) await downTo(AHEAD_SECONDS);
      if (over()) return;
      if (unplayable()) throw new Error('unplayable');
      const answer = await ask(room, id, n, cut.signal, true);
      count = countOf(answer);
      const type = answer.headers.get('Content-Type') ?? '';
      const inOne = !type.startsWith('text/event-stream');
      refused ||= inOne && !type.startsWith('audio/mpeg');
      if (unplayable()) throw new Error('unplayable');
      for await (const mp3 of inOne ? [new Uint8Array(await answer.arrayBuffer())] : soundsOf(answer)) {
        if (over()) return;
        await flow.add(mp3).catch((error) => {
          refused = true;
          throw error;
        });
      }
    }
    await toTheEnd();
    if (over()) return;
    if (unplayable()) throw new Error('unplayable');
    stopAloud();
  } catch (error) {
    if (over()) return;
    if (unplayable() && !heard) {
      // The other way then, now and for as long as this page stands. The tap has opened the player for that one too.
      flows = false;
      cut.abort();
      playNothing();
      await read(room, message, mine, null);
      return;
    }
    // What is here already is still heard.
    await toTheEnd();
    if (!over()) await cannotGoOn(room, message, n, error);
  }
}

/** Piece by piece, each when it is here whole. */
async function read(room: string, message: WorkbenchMessage, mine: number, first: Kept | null): Promise<void> {
  const { id } = message;
  const over = () => turn !== mine;
  const cut = (asked = new AbortController());
  const made = first ? [first.piece.url] : [];
  const askNext = (n: number): Coming => {
    const coming: Coming = { here: null, answer: askFor(room, id, n, cut.signal).then((piece) => {
      if (over()) URL.revokeObjectURL(piece.url);
      else made.push(piece.url);
      return (coming.here = piece);
    }) };
    // Its failure counts when its turn comes, not while the one before it still plays.
    coming.answer.catch(() => undefined);
    return coming;
  };
  let n = first?.n ?? 0;
  // The piece kept from a refused start has to begin in this tap, before anything is waited for.
  let piece = first?.piece ?? null;
  let next = first ? null : askNext(n);
  try {
    while (piece || next) {
      if (!piece) {
        // Between two pieces the player goes on with nothing, where the next is not here yet.
        if (n > 0 && !next!.here) playNothing();
        piece = next!.here ?? await next!.answer;
        if (over()) return;
      }
      const { count } = piece;
      next = null;
      await playPiece(piece, () => {
        if (n + 1 < count) next = askNext(n + 1);
        inPhase(id, 'speaking');
      });
      if (over()) return;
      piece = null;
      n += 1;
    }
    stopAloud();
  } catch (error) {
    if (over()) return;
    if (error instanceof DOMException && error.name === 'NotAllowedError' && piece) {
      cannot(id, { why: 'failed' });
      kept = { id, n, piece };
    } else {
      await cannotGoOn(room, message, n, error);
    }
  } finally {
    made.forEach((url) => {
      if (url !== kept?.piece.url) URL.revokeObjectURL(url);
    });
  }
}

async function cannotGoOn(room: string, message: WorkbenchMessage, n: number, error: unknown): Promise<void> {
  if (error instanceof Refused && error.trouble === 'ask') {
    stopAloud();
    const now = turn;
    await refreshVoiceConsent();
    // In answer to his tap, never in the middle of a message: a yes taken back meanwhile just ends it.
    if (n > 0 || turn !== now) return;
    if (knownVoiceConsent() !== 'granted') askThenRead(room, message);
  } else {
    cannot(message.id, error instanceof Refused ? (error.trouble as AloudTrouble) : { why: 'failed' });
    // Perhaps voice was switched off here since this page last looked: then its buttons go.
    void refreshVoiceConsent();
  }
}

// A yes taken back, in another window too, or voice switched off for this Avibe, ends what is being read.
subscribeVoiceConsent(() => {
  if (reading && !(readAloudOffered() && knownVoiceConsent() === 'granted')) stopAloud();
});

/** A partner's words, not his own and not a notice, with something in them that can be said. */
export const canReadAloud = (message: WorkbenchMessage | undefined): message is WorkbenchMessage =>
  Boolean(message && message.author === 'agent' && message.platform === 'avibe' && (message.type === 'result' || message.type === 'output')
    && !message.withdrawn && !message.delivery_pending && hasWords(message.text ?? ''));

/** Without its blocks of code, its tables and its addresses, are there words left? The host decides; this only spares him a
 *  button that has nothing to do. */
const hasWords = (text: string) => /[\p{L}\p{N}]/u.test(
  text.replace(/^ {0,3}(```|~~~)[\s\S]*?(?:^ {0,3}\1.*$|$(?![\s\S]))/gm, '').replace(/^ {0,3}\|.*$/gm, '').replace(/https?:\/\/\S+/g, ''),
);

/** How it stands with this message: being read, or just said why it could not be. */
export function useAloud(id: string | undefined): { phase: AloudPhase | null; trouble: AloudTrouble | null } {
  const phaseNow = () => (id && reading?.id === id ? reading.phase : null);
  const troubleNow = () => (id && said?.id === id ? said.trouble : null);
  const phase = useSyncExternalStore(subscribe, phaseNow, phaseNow);
  const trouble = useSyncExternalStore(subscribe, troubleNow, troubleNow);
  return { phase, trouble };
}
