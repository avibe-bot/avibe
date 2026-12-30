// A partner's message read aloud (「念出来」; ui/design: chat/read-aloud/*), one at a time. The bar of a message, the small
// buttons beside it and the mark on its corner all look here. The host cuts the message into pieces and speaks them
// (`core/read_aloud.py`); this page asks for the first at the tap and for each next one while the one before it plays, so
// that after a stop nothing more is asked for.
import { useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '../context/ApiContext';
import { apiFetch } from './apiFetch';
import { leaveSound, takeSound } from './oneSound';
import { askReadAloudConsent, knownReadAloudConsent, refreshVoiceConsent } from './voiceConsent';

/** Between the tap and the first sound, and while it sounds. */
export type AloudPhase = 'waiting' | 'speaking';
/** Why it could not: this month's part is used up (until `again`, a day), nothing in it can be said, or it did not come. */
export type AloudTrouble = { why: 'usedUp'; again: string } | { why: 'nothing' } | { why: 'failed' };

/** How long the line that says why it could not stands there before it goes by itself. */
const SAID_MS = 4000;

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

/** A quarter of a second of nothing, 8 kHz and 8 bit. */
function nothing(): string {
  const bytes = new Uint8Array(44 + 2000).fill(128);
  const view = new DataView(bytes.buffer);
  const word = (at: number, text: string) => Array.from(text).forEach((letter, i) => view.setUint8(at + i, letter.charCodeAt(0)));
  word(0, 'RIFF');
  view.setUint32(4, 36 + 2000, true);
  word(8, 'WAVEfmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 8000, true);
  view.setUint32(28, 8000, true);
  view.setUint16(32, 1, true);
  view.setUint16(34, 8, true);
  word(36, 'data');
  view.setUint32(40, 2000, true);
  return URL.createObjectURL(new Blob([bytes], { type: 'audio/wav' }));
}
let silence: string | null = null;

// One element for every piece. A phone lets a sound out a second after the tap only from a player that the tap itself has
// opened: so it opens on nothing, which it goes on playing until the first piece is there, and between two pieces.
let player: HTMLAudioElement | null = null;
/** A phone that refused the later start all the same: the piece is kept, and the next tap plays it at once. */
let kept: { id: string; piece: Piece } | null = null;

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
    sound.loop = false;
    sound.src = piece.url;
    sound.onended = () => resolve();
    sound.onerror = () => reject(new Error('unplayable'));
    sound.play().then(() => {
      began();
      sound.onpause = () => {
        if (!sound.ended) stopAloud();
      };
    }, reject);
  });
}

// ----- The pieces -----

type Piece = { url: string; count: number };
class Refused extends Error {
  readonly trouble: AloudTrouble | 'ask';
  constructor(trouble: AloudTrouble | 'ask') {
    super('refused');
    this.trouble = trouble;
  }
}

async function askFor(room: string, id: string, piece: number, signal: AbortSignal): Promise<Piece> {
  const answer = await apiFetch(`/api/sessions/${encodeURIComponent(room)}/messages/${encodeURIComponent(id)}/aloud`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ piece }),
    signal,
  });
  if (!answer.ok) {
    const body = (await answer.json().catch(() => null)) as { code?: string; again_on?: string } | null;
    if (body?.code === 'read_aloud_consent_required') throw new Refused('ask');
    // Switched off since this page last looked: its buttons go.
    if (body?.code === 'voice_unavailable') void refreshVoiceConsent();
    if (body?.code === 'voice_used_up') throw new Refused({ why: 'usedUp', again: body.again_on ?? '' });
    throw new Refused({ why: body?.code === 'nothing_to_read' ? 'nothing' : 'failed' });
  }
  return { url: URL.createObjectURL(await answer.blob()), count: Number(answer.headers.get('X-Aloud-Pieces')) || 1 };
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
    player.pause();
  }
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

/** Must run in the tap itself: see `player`. Asks first, once for each account, whether the text may go to the service that
 *  speaks it, and reads after a yes. */
export function readAloud(room: string, message: WorkbenchMessage): void {
  stopAloud();
  if (knownReadAloudConsent().consent !== 'granted') {
    const mine = turn;
    playNothing();
    player!.pause();
    void askReadAloudConsent().then((yes) => {
      if (yes && turn === mine) readAloud(room, message);
    });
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
  const first = kept?.id === id ? kept.piece : null;
  kept = null;
  if (!first) playNothing();
  reading = { id, phase: 'waiting' };
  told();
  void read(room, id, mine, first);
}

async function read(room: string, id: string, mine: number, first: Piece | null): Promise<void> {
  const over = () => turn !== mine;
  const cut = (asked = new AbortController());
  const ask = (piece: number) => {
    const answer = askFor(room, id, piece, cut.signal);
    // Its failure counts when its turn comes, not while the one before it still plays.
    answer.catch(() => undefined);
    return answer;
  };
  let piece: Piece | null = null;
  try {
    let next: Promise<Piece> | null = first ? null : ask(0);
    for (let n = 0; n === 0 || next; n += 1) {
      // The piece kept from a refused start has to begin in this tap, before anything is waited for.
      const now: Piece = next ? await next : first!;
      if (over()) {
        URL.revokeObjectURL(now.url);
        return;
      }
      piece = now;
      next = null;
      await playPiece(now, () => {
        if (over()) return;
        if (n + 1 < now.count) next = ask(n + 1);
        if (reading?.phase === 'speaking') return;
        reading = { id, phase: 'speaking' };
        told();
      });
      if (over()) return;
      URL.revokeObjectURL(now.url);
      piece = null;
      if (next) playNothing();
    }
    stopAloud();
  } catch (error) {
    if (over()) return;
    if (error instanceof Refused && error.trouble === 'ask') {
      stopAloud();
      await refreshVoiceConsent();
      void askReadAloudConsent();
    } else if (error instanceof DOMException && error.name === 'NotAllowedError' && piece) {
      const held = { id, piece };
      piece = null;
      cannot(id, { why: 'failed' });
      kept = held;
    } else cannot(id, error instanceof Refused ? (error.trouble as AloudTrouble) : { why: 'failed' });
  } finally {
    if (piece) URL.revokeObjectURL(piece.url);
  }
}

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
  const phase = useSyncExternalStore(subscribe, () => (id && reading?.id === id ? reading.phase : null));
  const trouble = useSyncExternalStore(subscribe, () => (id && said?.id === id ? said.trouble : null));
  return { phase, trouble };
}
