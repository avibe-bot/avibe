// A partner's message read aloud (「念出来」; ui/design: chat/read-aloud/*), one at a time. The bar of a message, the small
// buttons beside it and the mark on its corner all look here. This file is what they draw and what a press needs at once: the
// reading itself (`readAloudPart.ts`) comes when the page is idle, or else with the first press.
import { useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '../context/ApiContext';
import { leaveSound, takeSound } from './oneSound';
import { isAnyVoiceCaptureActive } from './voiceRuntimeLoader';

/** Between the tap and the first sound, or where the next sound is late, and while it sounds. */
export type AloudPhase = 'waiting' | 'speaking';
/** Why it could not: this month's part is used up (until `again`, a day), he is speaking himself, nothing in it can
 *  be said, or it did not come. */
export type AloudTrouble = { why: 'usedUp'; again: string } | { why: 'recording' | 'nothing' | 'failed' };

/** How long the line that says why it could not stands there before it goes by itself. */
const SAID_MS = 4000;

export let reading: { id: string; phase: AloudPhase } | null = null;
let said: { id: string; trouble: AloudTrouble } | null = null;
let saidTimer: number | undefined;
const listeners = new Set<() => void>();
const told = () => listeners.forEach((each) => each());
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

export function show(next: typeof reading): void {
  reading = next;
  told();
}

export function unsay(): void {
  window.clearTimeout(saidTimer);
  said = null;
}

export function say(id: string, trouble: AloudTrouble): void {
  unsay();
  said = { id, trouble };
  told();
  saidTimer = window.setTimeout(() => {
    said = null;
    told();
  }, SAID_MS);
}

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
export let player: HTMLAudioElement | null = null;
export const openPlayer = (): HTMLAudioElement => (player ??= new Audio());
export function playNothing(): void {
  const player = openPlayer();
  player.onended = null;
  player.onpause = null;
  player.loop = true;
  player.src = silence ??= nothing();
  void player.play().catch(() => undefined);
}

// ----- The part that reads -----

let part: typeof import('./readAloudPart') | null = null;
let coming: Promise<void> | null = null;
/** Fetches it, once; after a failure the next call tries again. */
export function loadReadAloud(): Promise<void> {
  coming ??= import('./readAloudPart').then((here) => {
    part = here;
  }, (error) => {
    coming = null;
    throw error;
  });
  return coming;
}

/** The button for this message has come into sight: what the part that reads can have ready for the press. */
export const aloudInSight = (room: string, id: string): void => part?.aloudInSight(room, id);

/** A film or a recording of the page begins to sound. (The player itself stands in no document.) */
export const anotherPlays = (event: Event) => {
  if (event.target instanceof HTMLMediaElement && !event.target.muted) stopAloud();
};

/** The press that waits for that part. */
let press: object | null = null;
function letGo(): void {
  press = null;
  leaveSound(stopAloud);
  document.removeEventListener('play', anotherPlays, true);
}

export function stopAloud(): void {
  if (part) {
    part.stopAloud();
    return;
  }
  if (!press) return;
  letGo();
  player?.pause();
  show(null);
}

/** Must run in the tap itself, for the player's sake. Where the part that reads is not here yet, the tap opens the player all
 *  the same and shows that it waits; should the part not come, the corner says so and the next tap tries again. */
export function readAloud(room: string, message: WorkbenchMessage): void {
  if (part) {
    part.readAloud(room, message);
    return;
  }
  stopAloud();
  const mine = (press = {});
  takeSound(stopAloud);
  document.addEventListener('play', anotherPlays, true);
  // While he is recording nothing is opened beside it.
  if (!isAnyVoiceCaptureActive()) playNothing();
  unsay();
  show({ id: message.id, phase: 'waiting' });
  loadReadAloud().then(() => {
    if (press !== mine) return;
    letGo();
    part!.readAloud(room, message);
  }, () => {
    if (press !== mine) return;
    stopAloud();
    say(message.id, { why: 'failed' });
  });
}

// ----- What the page draws -----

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
