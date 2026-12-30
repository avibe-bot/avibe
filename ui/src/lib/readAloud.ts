// SCRATCH (the read-aloud lab), a proposal: one message read aloud at a time. Whoever can speak (the engine) is
// put here; the bar of a message, the small buttons beside it and the mark on its corner all look here. Another
// message read stops the one before, and leaving the chat stops it too.
import { useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '../context/ApiContext';

/** Between the tap and the first sound, and while it sounds. */
export type AloudPhase = 'waiting' | 'speaking';
/** Why it could not: this month's voice is used up, or it did not come through. */
export type AloudTrouble = 'usedUp' | 'failed';

export interface AloudEngine {
  /** False where speech is not set up: then nothing offers to read. */
  available: boolean;
  /** Begins to read. It tells when the first sound comes, when it has ended, or why it cannot; what it returns
   *  cuts it off. */
  begin: (message: WorkbenchMessage, tell: { sound: () => void; end: () => void; cannot: (why: AloudTrouble) => void }) => () => void;
}

/** How long the line that says why it could not stands there before it goes by itself. */
const SAID_MS = 4000;

let engine: AloudEngine = { available: false, begin: () => () => undefined };
let reading: { id: string; phase: AloudPhase } | null = null;
let said: { id: string; why: AloudTrouble } | null = null;
let cut: (() => void) | null = null;
let turn = 0;
let saidTimer: number | null = null;
const listeners = new Set<() => void>();
const told = () => listeners.forEach((each) => each());
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

export function setAloudEngine(next: AloudEngine) {
  stopAloud();
  engine = next;
  told();
}

export function stopAloud() {
  turn += 1;
  cut?.();
  cut = null;
  if (!reading) return;
  reading = null;
  told();
}

export function readAloud(message: WorkbenchMessage) {
  stopAloud();
  const mine = turn;
  if (saidTimer !== null) window.clearTimeout(saidTimer);
  said = null;
  reading = { id: message.id, phase: 'waiting' };
  told();
  cut = engine.begin(message, {
    sound: () => {
      if (turn !== mine) return;
      reading = { id: message.id, phase: 'speaking' };
      told();
    },
    end: () => {
      if (turn !== mine) return;
      cut = null;
      reading = null;
      told();
    },
    cannot: (why) => {
      if (turn !== mine) return;
      cut = null;
      reading = null;
      said = { id: message.id, why };
      told();
      saidTimer = window.setTimeout(() => {
        if (said?.id !== message.id) return;
        said = null;
        told();
      }, SAID_MS);
    },
  });
}

/** A partner's words, not his own and not a notice. */
export const canReadAloud = (message: WorkbenchMessage | undefined): message is WorkbenchMessage =>
  Boolean(message && message.author === 'agent' && (message.type === 'result' || message.type === 'output') && !message.withdrawn && message.text?.trim());

/** How it stands with this message: being read, or just said why it could not be. */
export function useAloud(id: string | undefined): { phase: AloudPhase | null; why: AloudTrouble | null } {
  const phase = useSyncExternalStore(subscribe, () => (id && reading?.id === id ? reading.phase : null));
  const why = useSyncExternalStore(subscribe, () => (id && said?.id === id ? said.why : null));
  return { phase, why };
}

export function useAloudAvailable(): boolean {
  return useSyncExternalStore(subscribe, () => engine.available);
}
