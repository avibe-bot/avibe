// How a message is read aloud: the part of `readAloud.ts` that no first screen needs. The host cuts the message into pieces and
// speaks them (`core/read_aloud.py`); this page asks for the first at the tap and for each next one while the one before it
// plays, so that after a stop nothing more is asked for. Where the browser can, it plays a piece while it is still being made.
import type { WorkbenchMessage } from '../context/ApiContext';
import { apiFetch } from './apiFetch';
import { leaveSound, takeSound } from './oneSound';
import { anotherPlays, openPlayer, player, playNothing, reading, say, show, unsay, type AloudPhase, type AloudTrouble } from './readAloud';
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

/** With so much of the message left to sound, the next piece is asked for: soon enough to be there in time, and late enough
 *  that a stop has not asked for much that nobody hears. */
const AHEAD_SECONDS = 5;
/** A silence longer than this, because the voice is still being made, is shown as the waiting it is. */
const SILENCE_MS = 500;

/** The host keeps the line that was opened beforehand for a minute (`core/cloud_line.py`). */
const LINE_MS = 30_000;

/** Which tap the work belongs to: what an earlier one still has under way ends nothing here. */
let turn = 0;
let asked: AbortController | null = null;
// ----- The player -----

/** A phone that refused the later start all the same: the piece is kept, and the next tap plays it at once. */
let kept: Kept | null = null;
/** Ends the piece that plays, for a stop: what waited for its end goes on, sees that it is over and tidies up. */
let endPiece: (() => void) | null = null;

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
type Kept = { id: string; n: number; piece: Piece; stream: boolean };
/** A piece asked for, and the piece itself as soon as it is here. */
type Coming = { answer: Promise<Piece>; here: Piece | null };
class Refused extends Error {
  readonly trouble: AloudTrouble | 'ask';
  constructor(trouble: AloudTrouble | 'ask') {
    super('refused');
    this.trouble = trouble;
  }
}

const post = (room: string, id: string, body: object, signal?: AbortSignal) =>
  apiFetch(`/api/sessions/${encodeURIComponent(room)}/messages/${encodeURIComponent(id)}/aloud`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });

let lineUntil = 0;
/** The button for this message has come into sight. The host opens its line to avibe.bot now, and the press need not wait for it. */
export function aloudInSight(room: string, id: string): void {
  if (performance.now() < lineUntil || !readAloudOffered() || knownVoiceConsent() !== 'granted') return;
  lineUntil = performance.now() + LINE_MS;
  void post(room, id, { soon: true }).catch(() => undefined);
}

/** `stream`: as it is being made, where the host has it so; the answer's type says which. */
async function ask(room: string, id: string, piece: number, signal: AbortSignal, stream = false): Promise<Response> {
  // Until it is answered nothing else may take the line that is open: after a press the mouse is over a message again at once.
  lineUntil = Infinity;
  const answer = await post(room, id, stream ? { piece, stream } : { piece }, signal).finally(() => {
    lineUntil = 0;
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

/** The host cuts a message otherwise for who asks with `stream`: the pieces of one reading are all asked for in one way. */
async function askFor(room: string, id: string, n: number, signal: AbortSignal, stream: boolean): Promise<Piece> {
  const answer = await ask(room, id, n, signal, stream);
  return { url: URL.createObjectURL(await answer.blob()), count: countOf(answer) };
}

// ----- Reading -----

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
  if (reading) show(null);
}

function cannot(id: string, trouble: AloudTrouble): void {
  stopAloud();
  say(id, trouble);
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
  unsay();
  const mine = turn;
  const { id } = message;
  const first = kept?.id === id ? kept : null;
  if (kept && !first) URL.revokeObjectURL(kept.piece.url);
  kept = null;
  const flow = first || !flows ? null : openSoundFlow(openPlayer());
  if (!first && !flow) playNothing();
  show({ id, phase: 'waiting' });
  void (flow ? readFlowing(room, message, mine, flow) : read(room, message, mine, first));
}

function inPhase(id: string, phase: AloudPhase): void {
  if (reading?.phase === phase) return;
  show({ id, phase });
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
  /** The first piece, where it came in one. */
  let whole: Blob | null = null;
  let count = 1;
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
    for (; n < count; n += 1) {
      if (n > 0) await downTo(AHEAD_SECONDS);
      if (over()) return;
      if (unplayable()) throw new Error('unplayable');
      const answer = await ask(room, id, n, cut.signal, true);
      count = countOf(answer);
      const type = answer.headers.get('Content-Type') ?? '';
      const inOne = type.startsWith('text/event-stream') ? null : new Uint8Array(await answer.arrayBuffer());
      if (over()) return;
      if (inOne && n === 0) whole = new Blob([inOne], { type });
      refused ||= inOne !== null && !type.startsWith('audio/mpeg');
      if (unplayable()) throw new Error('unplayable');
      for await (const mp3 of inOne ? [inOne] : soundsOf(answer)) {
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
      if (!whole) playNothing();
      // A first piece that is here is paid for and waited for: it is played, not asked for again.
      await read(room, message, mine, whole && { id, n: 0, piece: { url: URL.createObjectURL(whole), count }, stream: true });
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
    const coming: Coming = { here: null, answer: askFor(room, id, n, cut.signal, first?.stream ?? false).then((piece) => {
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
      kept = { id, n, piece, stream: first?.stream ?? false };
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
