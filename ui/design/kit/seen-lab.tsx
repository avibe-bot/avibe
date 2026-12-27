// SCRATCH, a prototype to try with a finger (never merged). 「已看到」: after he sends a message in a topic,
// the one certain fact is that the partner has SEEN it (it went out to the model). Not "is working", not
// "will answer". Five signs for that one fact, on the shipped chat page: the page, its bubbles, avatars and
// composer are the product's own; only the sign is new, and it is put onto the page from outside (nothing
// in src/ is touched).
//   lab         a small server of its own: it takes what he sends, says "seen" after 1.5 s (the partner is
//               idle) or 9 s (it is busy), and answers in about half the cases
//   SeenLab     the strip of switches above the page, and the layer that puts the sign onto the rows
// The signs:
//   emoji   👀 on the corner of his bubble; one in the whole chat, at the last message it has seen
//   tick    a tick in the line under the bubble: light when sent, mint when seen; on every message
//   face    the partner's small face in that line; one, it slides on, and becomes the reply's own face
//   bubble  no mark: the bubble is pale until seen, light passes over it once, then it is solid
//   eyes    two small dots beside his bubble that open, blink once and look at it; one pair
// Every motion is one short run (under 400 ms), nothing loops. With reduced motion the same end states
// stand without movement. A screen reader hears 「已看到」.
import { type ReactNode, type RefObject, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import { BotAvatar } from '@/components/ui/bot-avatar';
import type { WorkbenchMessage } from '@/context/ApiContext';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

import { designNetwork } from '../shell/network';

export type SeenVariant = 'emoji' | 'tick' | 'face' | 'bubble' | 'eyes';
export const SEEN_VARIANTS: { id: SeenVariant; label: string }[] = [
  { id: 'emoji', label: '1 👀' },
  { id: 'tick', label: '2 对勾' },
  { id: 'face', label: '3 头像' },
  { id: 'bubble', label: '4 气泡' },
  { id: 'eyes', label: '5 眼睛' },
];

const SEEN_WORD = '已看到';
const IDLE_MS = 1500;
const BUSY_MS = 9000;
const ANSWER_MS = 2300;

// ----- The lab's own small server -----

/** The mark of a changed message: as shipped, a word in the line under the bubble, a page's edge, the pencil alone. */
export type ChangedVariant = 'today' | 'line' | 'edge' | 'pencil';
export interface Version {
  text: string;
  at: string;
  /** The buttons offered under that wording. */
  buttons?: string[];
}

/** An emoji somebody put on a message: he, the partner, or another person who can read the topic. */
export interface Reaction {
  emoji: string;
  by: 'he' | 'it' | 'other';
}
/** What a message quotes, as the server serves it (`quote` on a row). `sentence`: words were picked, not the
 *  whole message; `changed`: the quoted message was rewritten since. */
export interface Quote {
  message_id: string;
  author: 'user' | 'agent';
  text: string;
  state: 'ok' | 'withdrawn';
  kind?: 'image' | 'file';
  name?: string;
  sentence?: boolean;
  /** He chose to quote it (the bar's 引用): shown wherever it stands. */
  chosen?: boolean;
  changed?: boolean;
}

/** His emoji on some words of a message: which letters (counted without spaces, from `start`), and the words
 *  themselves, which is what the partner is told. `start` below zero: not found on the page yet. */
export interface WordMark {
  start: number;
  length: number;
  words: string;
  emoji: string;
}

export interface LabState {
  variant: SeenVariant;
  /** `false`: the lab's own seen signs are off (another layer draws them). */
  signs: boolean;
  reactions: Record<string, Reaction[]>;
  /** His emojis on words, by message. */
  marks: Record<string, WordMark[]>;
  /** Where an emoji on words stands: small on the upper right corner of the words, out of the flow; in the
   *  line, after the words; or on the bubble's edge, beside their line. */
  form: 'corner' | 'inline' | 'edge';
  /** What he is about to quote: a message, and the words picked from it (null: the whole message). */
  draft: { id: string; text: string | null } | null;
  /** The eyes: the animated set's own pair, played once when his message is seen; or the drawn pair, which
   *  opens, rolls for a moment and rests. */
  eyes: 'noto' | 'drawn';
  changed: ChangedVariant;
  /** Every wording a changed message has had, the current one last. */
  versions: Record<string, Version[]>;
  /** A name for a message, by which a frame or the strip finds it. */
  cases: Record<string, string>;
  /** The changed message whose old and new words stand open in its bubble. */
  open: string | null;
  busy: boolean;
  messages: WorkbenchMessage[];
  /** His messages the partner has seen. */
  seen: Record<string, true>;
  /** What a screen reader is told. */
  said: string;
}

interface LabSetup {
  sessionId: string;
  messages: WorkbenchMessage[];
  /** Of his messages, the ones not seen yet; every other one is seen. */
  unseen?: string[];
  variant?: SeenVariant;
  signs?: boolean;
  reactions?: Record<string, Reaction[]>;
  marks?: Record<string, WordMark[]>;
  form?: LabState['form'];
  eyes?: 'noto' | 'drawn';
  changed?: ChangedVariant;
  versions?: Record<string, Version[]>;
  cases?: Record<string, string>;
  /** What the partner adds to its last message each time it rewrites it. */
  tails?: string[];
  busy?: boolean;
  answers: string[];
  makeUser: (text: string, extra?: Partial<WorkbenchMessage>) => WorkbenchMessage;
  makeAgent: (text: string) => WorkbenchMessage;
}

/** The lab's messages are stamped now (the frame lets the real clock run again). */
export const labTime = () => new Date().toISOString();

function createLab() {
  let setup: LabSetup | null = null;
  let state: LabState = {
    variant: 'emoji', signs: true, reactions: {}, marks: {}, form: 'inline', draft: null, eyes: 'noto',
    changed: 'today', versions: {}, cases: {}, open: null, busy: false, messages: [], seen: {}, said: '',
  };
  const listeners = new Set<() => void>();
  let turnOpen = false;
  let answerNext = true;
  let answerTurn = 0;
  let round = 0;
  let busyTimer: number | null = null;

  const set = (next: Partial<LabState>) => {
    state = { ...state, ...next };
    for (const listener of [...listeners]) listener();
  };
  const sessionId = () => setup?.sessionId ?? '';
  const emit = (event: string, data: unknown) => designNetwork.emit(event, data);
  const unseenIds = () => state.messages.filter((each) => each.author === 'user' && !state.seen[each.id]).map((each) => each.id);

  const quoteOf = (id: string, sentence: string | null): Quote | null => {
    const target = state.messages.find((each) => each.id === id) as (WorkbenchMessage & { withdrawn?: boolean }) | undefined;
    if (!target) return null;
    const author = target.author === 'user' ? 'user' : 'agent';
    if (target.withdrawn) return { message_id: id, author, text: '', state: 'withdrawn' };
    const first = (target.text ?? '').split('\n').find((line) => line.trim() !== '') ?? '';
    const files = ((target.content as { attachments?: { kind?: string; name?: string }[] } | null)?.attachments ?? []);
    const text = sentence ?? first.replace(/^[#>\-*\s]+/, '').trim();
    return {
      message_id: id, author, text, state: 'ok',
      ...(sentence ? { sentence: true } : {}),
      ...(!text && files[0] ? (files[0].kind === 'image' ? { kind: 'image' as const } : { kind: 'file' as const, name: files[0].name }) : {}),
    };
  };
  /** What he sends carries what he was about to quote. */
  const quoted = (row: WorkbenchMessage): WorkbenchMessage => {
    if (!state.draft) return row;
    const quote = quoteOf(state.draft.id, state.draft.text);
    set({ draft: null });
    return quote ? ({ ...row, quote: { ...quote, chosen: true } } as WorkbenchMessage) : row;
  };
  const endTurn = () => {
    turnOpen = false;
    if (!state.busy) emit('turn.end', { session_id: sessionId() });
  };
  const answer = (text?: string) => {
    if (!setup) return;
    const row = setup.makeAgent(text ?? setup.answers[answerTurn % setup.answers.length]);
    answerTurn += 1;
    set({ messages: [...state.messages, row] });
    emit('message.new', row);
    endTurn();
  };
  /** Everything waiting has been seen: in about half the cases the partner answers. */
  const afterSeen = () => {
    // A film has no answers of its own: the picture shows the sign.
    if (!setup || setup.answers.length === 0 || unseenIds().length > 0) return;
    round += 1;
    const mine = round;
    window.setTimeout(() => {
      if (mine !== round) return;
      const willAnswer = answerNext;
      answerNext = !answerNext;
      if (willAnswer) answer();
      else endTurn();
    }, ANSWER_MS);
  };
  const markSeen = (ids: string[]) => {
    const fresh = ids.filter((id) => !state.seen[id]);
    if (fresh.length === 0) return;
    const say = () => {
      window.setTimeout(() => state.said && set({ said: '' }), 900);
      afterSeen();
    };
    // Several at once: a mark that stands once goes straight to the last; ticks and bubbles turn one by one.
    if (state.variant !== 'tick' && state.variant !== 'bubble') {
      set({ seen: { ...state.seen, ...Object.fromEntries(fresh.map((id) => [id, true as const])) }, said: SEEN_WORD });
      return say();
    }
    fresh.forEach((id, index) => {
      window.setTimeout(() => {
        set({ seen: { ...state.seen, [id]: true }, said: SEEN_WORD });
        if (index === fresh.length - 1) say();
      }, index * 110);
    });
  };
  const scheduleSeen = (id: string) => {
    // A new message while an answer was being thought over: that answer covers it too.
    round += 1;
    if (!state.busy) {
      window.setTimeout(() => markSeen([id]), IDLE_MS);
      return;
    }
    // Busy: the partner takes everything that waits when its step ends, all at once.
    if (busyTimer !== null) return;
    busyTimer = window.setTimeout(() => {
      busyTimer = null;
      markSeen(unseenIds());
    }, BUSY_MS);
  };
  const addUser = (row: WorkbenchMessage) => {
    set({ messages: [...state.messages, row] });
    if (!state.busy && !turnOpen) {
      turnOpen = true;
      window.setTimeout(() => emit('turn.start', { session_id: sessionId() }), 40);
    }
    scheduleSeen(row.id);
  };

  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    get: () => state,
    /** Before the page reads anything: the conversation the frame opens with. */
    begin(next: LabSetup) {
      setup = next;
      const unseen = new Set(next.unseen ?? []);
      const seen: Record<string, true> = {};
      for (const each of next.messages) if (each.author === 'user' && !unseen.has(each.id)) seen[each.id] = true;
      state = {
        variant: next.variant ?? 'emoji',
        signs: next.signs ?? true,
        reactions: next.reactions ?? {},
        marks: next.marks ?? {},
        form: next.form ?? 'inline',
        draft: null,
        eyes: next.eyes ?? 'noto',
        changed: next.changed ?? 'today',
        versions: next.versions ?? {},
        cases: next.cases ?? {},
        open: null,
        busy: next.busy ?? false,
        messages: next.messages,
        seen,
        said: '',
      };
    },
    setEyes: (eyes: 'noto' | 'drawn') => set({ eyes }),
    setForm: (form: LabState['form']) => set({ form }),
    /** His emoji on some words. The same one again on the same words takes it back, another one takes its
     *  place; words that reach into words marked already take that mark's place. */
    markWords(id: string, next: WordMark) {
      const had = state.marks[id] ?? [];
      const same = had.find((each) => each.start === next.start && each.length === next.length);
      const rest = had.filter((each) => each === same || each.start < 0 || each.start + each.length <= next.start || next.start + next.length <= each.start);
      const now = !same ? [...rest, next] : same.emoji === next.emoji ? rest.filter((each) => each !== same) : rest.map((each) => (each === same ? next : each));
      set({ marks: { ...state.marks, [id]: now } });
    },
    /** A mark made before its words stood on the page has been found there. Nothing is told: nothing changed. */
    foundWords(id: string, mark: WordMark, start: number, length: number) {
      mark.start = start;
      mark.length = length;
      void id;
    },
    clearWords: () => set({ marks: {} }),
    setDraft: (draft: LabState['draft']) => set({ draft }),
    /** A quote of a message as the server would serve it: the words picked, or its first line. */
    quoteOf,
    /** An emoji on a message. The same one again takes it back; another one takes its place. */
    react(id: string, emoji: string, by: Reaction['by'] = 'he') {
      const had = state.reactions[id] ?? [];
      const mine = had.find((each) => each.by === by);
      const rest = had.filter((each) => each.by !== by);
      // The partner's emoji is what its Turn came to.
      if (by === 'it') endTurn();
      set({ reactions: { ...state.reactions, [id]: mine?.emoji === emoji ? rest : [...rest, { emoji, by }] } });
    },
    /** The partner says something, pointing at a message of his (and at words in it). */
    answerTo(text: string, to?: string, sentence?: string) {
      if (!setup) return;
      const row = { ...setup.makeAgent(text), ...(to ? { quote: quoteOf(to, sentence ?? null) } : {}) } as WorkbenchMessage;
      set({ messages: [...state.messages, row] });
      emit('message.new', row);
      endTurn();
    },
    setChanged: (changed: ChangedVariant) => set({ changed, open: null }),
    toggleOpen: (id: string) => set({ open: state.open === id ? null : id }),
    /** Only the partner's latest message can be rewritten, and only until he has answered it. */
    canRewrite() {
      const last = state.messages[state.messages.length - 1];
      return Boolean(last && last.author !== 'user' && setup?.tails?.length);
    },
    /** The partner rewrites its last message: the same row, new words. */
    rewrite() {
      const last = state.messages[state.messages.length - 1];
      const tails = setup?.tails ?? [];
      if (!last || last.author === 'user' || tails.length === 0) return false;
      const had = state.versions[last.id] ?? [{ text: last.text ?? '', at: last.created_at }];
      const text = `${had[0].text}${tails[(had.length - 1) % tails.length]}`;
      const at = labTime();
      const row = { ...last, text, revision: had.length + 1, revised_at: at, updated_at: at };
      set({
        messages: state.messages.map((each) => (each.id === last.id ? row : each)),
        versions: { ...state.versions, [last.id]: [...had, { text, at }] },
      });
      emit('message.updated', row);
      return true;
    },
    setVariant: (variant: SeenVariant) => set({ variant }),
    setBusy(busy: boolean) {
      if (busy === state.busy) return;
      set({ busy });
      if (busy) emit('turn.start', { session_id: sessionId() });
      else if (!turnOpen) emit('turn.end', { session_id: sessionId() });
    },
    turnRunning: () => state.busy || turnOpen,
    /** The page's own send: the row the server answers with, after a moment as a server takes. */
    post(body: unknown): Promise<WorkbenchMessage | Record<string, never>> {
      const sent = (body ?? {}) as { text?: string; content?: Record<string, unknown>; metadata?: Record<string, unknown> };
      if (!setup) return Promise.resolve({});
      const row = quoted(setup.makeUser(String(sent.text ?? ''), { content: sent.content ?? {}, metadata: sent.metadata ?? {} }));
      return new Promise((resolve) => {
        window.setTimeout(() => {
          addUser(row);
          resolve(row);
        }, 180);
      });
    },
    /** A ready message, as if sent from here: it arrives by the stream, as a message from another device does. */
    say(text: string, extra?: Partial<WorkbenchMessage>) {
      if (!setup) return;
      const row = quoted(setup.makeUser(text, extra));
      addUser(row);
      emit('message.new', row);
    },
    markSeen,
    /** For a film: the partner's answer, now. */
    answerNow: (text: string) => answer(text),
  };
}

export const lab = createLab();

// ----- Motion: one short run each, held still for a film, absent with reduced motion -----

let hold: number | null = null;
const calm = () => typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const EASE = 'cubic-bezier(0.2, 0.8, 0.2, 1)';

export function play(el: Element, frames: Keyframe[], ms: number, options: KeyframeAnimationOptions = {}): Animation | null {
  if (calm()) return null;
  const run = el.animate(frames, { duration: ms, easing: EASE, fill: 'backwards', ...options });
  if (hold !== null) {
    // Stood still at its moment. A rate of zero, not a pause: the screenshot finishes what is merely paused.
    run.playbackRate = 0;
    run.currentTime = hold;
  }
  return run;
}
export const after = (run: Animation | null, then: () => void) => {
  if (!run) then();
  else if (hold === null) void run.finished.then(then, then);
};

// ----- Where a sign stands on a row of his -----

interface Parts {
  column: HTMLElement;
  bubble: HTMLElement;
  /** The line under the bubble: the time, with the voice mark when it was spoken. */
  meta: HTMLElement | null;
}
function partsOf(root: HTMLElement, id: string): Parts | null {
  const row = root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(id)}"]`);
  const column = row?.firstElementChild as HTMLElement | null | undefined;
  if (!column) return null;
  const bubble = Array.from(column.children).find((each) => each.className.includes('rounded-tr-md')) as HTMLElement | undefined;
  if (!bubble) return null;
  const meta = bubble.nextElementSibling as HTMLElement | null;
  return { column, bubble, meta: meta && !meta.dataset.seenMark ? meta : null };
}
/** A place at the right end of the line under the bubble; the line makes room for it, and slides to do so. */
function atLineEnd(el: HTMLElement, parts: Parts, size: number, move = false) {
  parts.column.style.position = 'relative';
  if (parts.meta) {
    if (parts.meta.dataset.seenPad === undefined) {
      parts.meta.style.paddingRight = `${size + 6}px`;
      parts.meta.dataset.seenPad = '';
      if (move) play(parts.meta, [{ transform: `translateX(${size + 6}px)` }, { transform: 'none' }], 240);
    }
    el.style.top = `${parts.meta.offsetTop + (parts.meta.offsetHeight - size) / 2}px`;
  } else {
    el.style.top = `${parts.bubble.offsetTop + parts.bubble.offsetHeight + 4}px`;
  }
  if (el.parentElement !== parts.column) parts.column.appendChild(el);
}
/** The lines that made room take it back, but for `keep`. */
function giveBack(root: HTMLElement, keep: HTMLElement | null, move: boolean) {
  for (const padded of root.querySelectorAll<HTMLElement>('[data-seen-pad]')) {
    if (padded === keep) continue;
    const by = parseFloat(padded.style.paddingRight) || 0;
    padded.style.paddingRight = '';
    delete padded.dataset.seenPad;
    if (move && by) play(padded, [{ transform: `translateX(-${by}px)` }, { transform: 'none' }], 240);
  }
}

const make = (className: string, kind: string) => {
  const el = document.createElement('span');
  el.className = className;
  el.dataset.seenMark = kind;
  el.setAttribute('role', 'img');
  el.setAttribute('aria-label', SEEN_WORD);
  return el;
};

// 1 · 👀 on the upper corner of his bubble, as a reaction stands on a message.
function emojiMark(parts: Parts, move: boolean) {
  const el = make('pointer-events-none absolute -left-3 -top-3 grid size-6 place-items-center rounded-full border border-edge bg-surface text-xs leading-none shadow-elevation-0', 'emoji');
  el.textContent = '👀';
  parts.bubble.style.position = 'relative';
  parts.bubble.appendChild(el);
  if (move) {
    play(
      el,
      [
        { transform: 'scale(0.3) rotate(-18deg)', opacity: 0 },
        { transform: 'scale(1.2) rotate(8deg)', opacity: 1, offset: 0.5 },
        { transform: 'scale(0.96) rotate(-4deg)', opacity: 1, offset: 0.78 },
        { transform: 'none', opacity: 1 },
      ],
      380,
    );
  }
  return el;
}
const shrinkAway = (el: HTMLElement, move: boolean) => {
  if (!move) return el.remove();
  after(play(el, [{ transform: 'none', opacity: 1 }, { transform: 'scale(0.5)', opacity: 0 }], 160, { fill: 'forwards' }), () => el.remove());
};

// 5 · Two small eyes beside his bubble: they open, blink once, and look at his words. Drawn, not an emoji:
// they take the theme's own colours and can move.
const EYE_W = 9;
const EYE_H = 12;
const PUPIL = 5;
const AHEAD = 'translateX(-1px)';
const LOOK = 'translateX(1px)';
function eyesMark(parts: Parts, move: boolean) {
  const el = make('pointer-events-none absolute flex items-center gap-0.5', 'eyes');
  for (let index = 0; index < 2; index += 1) {
    const eye = document.createElement('span');
    eye.className = 'relative block shrink-0 border border-muted bg-surface';
    eye.style.width = `${EYE_W}px`;
    eye.style.height = `${EYE_H}px`;
    eye.style.borderRadius = '50%';
    const pupil = document.createElement('span');
    pupil.className = 'absolute block rounded-full bg-foreground';
    pupil.style.width = `${PUPIL}px`;
    pupil.style.height = `${PUPIL}px`;
    pupil.style.left = `${(EYE_W - 2 - PUPIL) / 2}px`;
    pupil.style.top = `${(EYE_H - 2 - PUPIL) / 2 + 1}px`;
    // At rest they look at his words.
    pupil.style.transform = LOOK;
    eye.appendChild(pupil);
    el.appendChild(eye);
    if (move) {
      play(
        eye,
        [
          { transform: 'scaleY(0)', opacity: 0 },
          { transform: 'scaleY(1)', opacity: 1, offset: 0.28 },
          { transform: 'scaleY(1)', offset: 0.44 },
          { transform: 'scaleY(0.1)', offset: 0.54 },
          { transform: 'scaleY(1)', offset: 0.66 },
          { transform: 'scaleY(1)' },
        ],
        380,
      );
      play(pupil, [{ transform: AHEAD }, { transform: AHEAD, offset: 0.66 }, { transform: LOOK }], 380);
    }
  }
  parts.column.appendChild(el);
  placeEyes(el, parts);
  return el;
}
function placeEyes(el: HTMLElement, parts: Parts) {
  parts.column.style.position = 'relative';
  el.style.right = `${parts.column.offsetWidth - parts.bubble.offsetLeft + 6}px`;
  // Level with the last line of his words.
  el.style.top = `${parts.bubble.offsetTop + parts.bubble.offsetHeight - 28}px`;
}
const closeEyes = (el: HTMLElement, move: boolean) => {
  if (!move) return el.remove();
  after(play(el, [{ transform: 'scaleY(1)', opacity: 1 }, { transform: 'scaleY(0)', opacity: 0 }], 130, { fill: 'forwards' }), () => el.remove());
};

// 2 · The tick in the line under the bubble.
const TICK = '<svg viewBox="0 0 24 24" class="size-3" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5" pathLength="1" stroke-dasharray="1" /></svg>';
function tick(root: HTMLElement, id: string, seen: boolean, appear: boolean, turn: boolean) {
  const parts = partsOf(root, id);
  if (!parts) return;
  let el = parts.column.querySelector<HTMLElement>(':scope > [data-seen-mark="tick"]');
  const isNew = !el;
  if (!el) {
    el = make('pointer-events-none absolute right-0.5 grid size-3 place-items-center', 'tick');
    el.innerHTML = TICK;
  }
  atLineEnd(el, parts, 12);
  // Light when sent, mint when seen.
  el.classList.toggle('text-mint-ink', seen);
  el.classList.toggle('text-muted', !seen);
  el.classList.toggle('opacity-50', !seen);
  if (seen) el.setAttribute('aria-label', SEEN_WORD);
  else el.removeAttribute('aria-label');
  if (isNew && appear) play(el, [{ opacity: 0 }, { opacity: 0.5 }], 160);
  if (turn) {
    const path = el.querySelector('path');
    if (path) play(path, [{ strokeDashoffset: 1 }, { strokeDashoffset: 0 }], 260);
    play(el, [{ transform: 'scale(1)' }, { transform: 'scale(1.35)', offset: 0.5 }, { transform: 'scale(1)' }], 340);
  }
}

// 4 · The bubble itself: pale until seen, then light passes over it once.
function bubbleState(root: HTMLElement, id: string, seen: boolean, turn: boolean) {
  const parts = partsOf(root, id);
  if (!parts) return;
  const { bubble } = parts;
  if (!seen) {
    bubble.style.opacity = '0.6';
    bubble.dataset.seenPale = '';
    return;
  }
  if (bubble.dataset.seenPale === undefined) return;
  delete bubble.dataset.seenPale;
  bubble.style.opacity = '';
  if (!turn) return;
  play(bubble, [{ opacity: 0.6 }, { opacity: 1 }], 240, { easing: 'ease-out' });
  bubble.style.position = 'relative';
  const veil = document.createElement('span');
  veil.dataset.seenMark = 'veil';
  veil.className = 'pointer-events-none absolute inset-0 overflow-hidden';
  veil.style.borderRadius = 'inherit';
  const band = document.createElement('span');
  band.className = 'absolute inset-y-0 w-1/2';
  band.style.left = '-50%';
  band.style.backgroundImage = 'linear-gradient(100deg, transparent, color-mix(in srgb, var(--color-mint) 34%, transparent), transparent)';
  veil.appendChild(band);
  bubble.appendChild(veil);
  const run = play(band, [{ transform: 'translateX(0)' }, { transform: 'translateX(300%)' }], 380, { easing: 'ease-in-out', fill: 'forwards' });
  after(run, () => veil.remove());
}

// ----- The layer: what stands where, after every change of the lab or of the page -----

interface Memory {
  first: boolean;
  variant: SeenVariant | null;
  /** His messages whose seeing has been shown; a later look at them moves nothing. */
  shown: Set<string>;
  /** His messages that stood here already when they were sent. */
  known: Set<string>;
  /** The one mark of 👀, the face and the eyes: on which message it stands, and the element. */
  at: string | null;
  mark: HTMLElement | null;
  face: Root | null;
}

function clear(root: HTMLElement, memory: Memory) {
  memory.face?.unmount();
  memory.face = null;
  for (const el of root.querySelectorAll('[data-seen-mark]')) el.remove();
  giveBack(root, null, false);
  for (const el of root.querySelectorAll<HTMLElement>('[data-seen-pale]')) {
    el.style.opacity = '';
    delete el.dataset.seenPale;
  }
  memory.at = null;
  memory.mark = null;
}

function faceMark(memory: Memory, partner: { name: string; avatar: BotAvatarSpec | null }) {
  memory.face?.unmount();
  const el = make('pointer-events-none absolute right-0.5 grid size-4 place-items-center', 'face');
  memory.face = createRoot(el);
  memory.face.render(<BotAvatar avatar={partner.avatar} name={partner.name} size={16} />);
  return el;
}
const centre = (rect: DOMRect) => ({ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 });

function apply(root: HTMLElement, state: LabState, memory: Memory, partner: { name: string; avatar: BotAvatarSpec | null }) {
  const first = memory.first;
  memory.first = false;
  if (!state.signs) return;
  if (memory.variant !== state.variant) {
    clear(root, memory);
    memory.variant = state.variant;
  }
  const mine = state.messages.filter((each) => each.author === 'user');
  if (first) {
    for (const each of mine) {
      memory.known.add(each.id);
      if (state.seen[each.id]) memory.shown.add(each.id);
    }
  }

  if (state.variant === 'tick' || state.variant === 'bubble') {
    for (const each of mine) {
      const seen = state.seen[each.id] === true;
      const turn = seen && !memory.shown.has(each.id);
      const appear = !memory.known.has(each.id);
      if (state.variant === 'tick') tick(root, each.id, seen, appear, turn);
      else bubbleState(root, each.id, seen, turn);
      // Only what was really drawn counts as shown: a row not on the page yet gets its turn later.
      if (partsOf(root, each.id)) {
        memory.known.add(each.id);
        if (seen) memory.shown.add(each.id);
      }
    }
    return;
  }

  // One mark: at his last seen message, as long as nothing of the partner stands after it.
  let last = state.messages.length - 1;
  while (last >= 0 && state.messages[last].author === 'user' && !state.seen[state.messages[last].id]) last -= 1;
  const tail = last >= 0 ? state.messages[last] : null;
  const target = tail && tail.author === 'user' ? tail.id : null;
  const reply = tail && tail.author !== 'user' ? tail.id : null;

  if (target === memory.at) {
    if (!target) return;
    const parts = partsOf(root, target);
    if (!parts) return;
    // The same place: kept where it belongs when the page lays itself out again, or made again, still.
    if (memory.mark?.isConnected) {
      if (state.variant === 'face') atLineEnd(memory.mark, parts, 16);
      else if (state.variant === 'eyes') placeEyes(memory.mark, parts);
      return;
    }
    memory.mark = state.variant === 'emoji' ? emojiMark(parts, false) : state.variant === 'eyes' ? eyesMark(parts, false) : faceMark(memory, partner);
    if (state.variant === 'face') atLineEnd(memory.mark, parts, 16);
    return;
  }

  const old = memory.mark?.isConnected ? memory.mark : null;
  if (target) {
    const parts = partsOf(root, target);
    if (!parts) return;
    const move = !memory.shown.has(target);
    memory.shown.add(target);
    if (state.variant === 'face') {
      // The same small face slides on from where it stood.
      const from = old ? old.getBoundingClientRect() : null;
      const el = old ?? faceMark(memory, partner);
      giveBack(root, parts.meta, move);
      atLineEnd(el, parts, 16, move);
      if (move) {
        if (from) {
          const to = el.getBoundingClientRect();
          const dy = Math.max(-240, Math.min(240, from.top - to.top));
          const far = Math.abs(from.top - to.top) > 240;
          play(el, [{ transform: `translate(${from.left - to.left}px, ${dy}px)`, opacity: far ? 0 : 1 }, { transform: 'none', opacity: 1 }], 320);
        } else {
          play(el, [{ transform: 'translateY(-14px) scale(0.6)', opacity: 0 }, { transform: 'none', opacity: 1 }], 280);
        }
      }
      memory.mark = el;
    } else {
      if (old) (state.variant === 'emoji' ? shrinkAway : closeEyes)(old, move);
      memory.mark = state.variant === 'emoji' ? emojiMark(parts, move) : eyesMark(parts, move);
    }
    memory.at = target;
    return;
  }

  // The partner has answered below it: the mark has done its work.
  if (!old) {
    memory.at = null;
    memory.mark = null;
    return;
  }
  const row = reply ? root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(reply)}"]`) : null;
  // The answer is not on the page yet: the mark waits for it.
  if (reply && !row) return;
  memory.at = null;
  memory.mark = null;
  if (state.variant === 'emoji') return shrinkAway(old, true);
  if (state.variant === 'eyes') return closeEyes(old, true);
  // The small face becomes the face of the answer.
  const face = row?.querySelector('[data-message-bubble]')?.previousElementSibling?.firstElementChild as HTMLElement | null | undefined;
  const done = () => {
    memory.face?.unmount();
    memory.face = null;
    old.remove();
  };
  // The time under his words takes its room back while the face leaves.
  giveBack(root, null, true);
  if (!face) return done();
  const from = centre(old.getBoundingClientRect());
  const to = centre(face.getBoundingClientRect());
  const grow = face.getBoundingClientRect().width / 16 || 1.5;
  play(face, [{ opacity: 0 }, { opacity: 0, offset: 0.9 }, { opacity: 1 }], 340, { easing: 'linear' });
  // The name waits for what travels across its place.
  for (const beside of Array.from(face.parentElement?.children ?? [])) {
    if (beside !== face) play(beside, [{ opacity: 0 }, { opacity: 0, offset: 0.7 }, { opacity: 1 }], 420, { easing: 'linear' });
  }
  after(
    play(old, [{ transform: 'none' }, { transform: `translate(${to.x - from.x}px, ${to.y - from.y}px) scale(${grow})` }], 340, { fill: 'forwards' }),
    done,
  );
}

function useSigns(page: RefObject<HTMLDivElement | null>, partner: { name: string; avatar: BotAvatarSpec | null }) {
  const memory = useRef<Memory>({ first: true, variant: null, shown: new Set(), known: new Set(), at: null, mark: null, face: null });
  useLayoutEffect(() => {
    const root = page.current;
    if (!root) return;
    let working = false;
    const observer = new MutationObserver(() => sync());
    const sync = () => {
      if (working) return;
      working = true;
      observer.disconnect();
      try {
        apply(root, lab.get(), memory.current, partner);
      } finally {
        observer.observe(root, { childList: true, subtree: true });
        working = false;
      }
    };
    sync();
    const stop = lab.subscribe(sync);
    window.addEventListener('resize', sync);
    return () => {
      observer.disconnect();
      stop();
      window.removeEventListener('resize', sync);
    };
  }, [page, partner]);
}

// ----- The strip above the page -----

export const chip = (on: boolean) =>
  `shrink-0 rounded-full border px-2.5 py-2 text-xs leading-none ${on ? 'border-foreground bg-foreground text-background' : 'border-edge bg-field text-muted'}`;

export interface ReadyMessage {
  label: string;
  /** One message, or several sent one after the other. */
  texts: string[];
  extra?: Partial<WorkbenchMessage>;
}

function Strip({ state, ready }: { state: LabState; ready: ReadyMessage[] }) {
  const dark = new URLSearchParams(window.location.search).get('theme') === 'dark';
  const remember = (key: string, value: string) => {
    const query = new URLSearchParams(window.location.search);
    query.set(key, value);
    window.history.replaceState(null, '', `?${query.toString()}`);
  };
  return (
    <div data-agent-hidden="" className="flex shrink-0 flex-col gap-1.5 border-b border-border bg-background px-2 py-1.5">
      <div className="flex items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        {SEEN_VARIANTS.map((each) => (
          <button
            key={each.id}
            type="button"
            className={chip(state.variant === each.id)}
            onClick={() => {
              lab.setVariant(each.id);
              remember('v', each.id);
            }}
          >
            {each.label}
          </button>
        ))}
        <button
          type="button"
          className={`${chip(false)} ml-auto`}
          onClick={() => {
            const query = new URLSearchParams(window.location.search);
            query.set('theme', dark ? 'light' : 'dark');
            window.location.search = `?${query.toString()}`;
          }}
        >
          {dark ? '浅色' : '深色'}
        </button>
      </div>
      <div className="flex items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        {[false, true].map((busy) => (
          <button
            key={String(busy)}
            type="button"
            className={chip(state.busy === busy)}
            onClick={() => {
              lab.setBusy(busy);
              remember('busy', busy ? '1' : '0');
            }}
          >
            {busy ? '正忙' : '空闲'}
          </button>
        ))}
        <span className="mx-1 h-3 w-px shrink-0 bg-border" />
        {ready.map((each) => (
          <button
            key={each.label}
            type="button"
            className={chip(false)}
            onClick={() => each.texts.forEach((text, index) => window.setTimeout(() => lab.say(text, each.extra), index * 450))}
          >
            {each.label}
          </button>
        ))}
      </div>
    </div>
  );
}

/**
 * The page with the sign on it. `film`: no strip; the last message of his is seen as soon as the page
 * stands, and the motion is held at `at` ms (null: it runs, and the picture is taken at rest).
 */
export function SeenLab({ children, partner, ready = [], film, asTouch, strip }: {
  children: ReactNode;
  partner: { name: string; avatar: BotAvatarSpec | null };
  ready?: ReadyMessage[];
  film?: { at: number | null; answer?: string };
  /** Drawn as a phone draws it (the time under a bubble always stands on touch), where the browser is none. */
  asTouch?: boolean;
  /** Another strip in place of the lab's own. */
  strip?: ReactNode;
}) {
  const state = useSyncExternalStore(lab.subscribe, lab.get);
  const page = useRef<HTMLDivElement>(null);
  const [who] = useState(partner);
  useSigns(page, who);
  // The page believes it fills the window: its heights are given the room it really has.
  useLayoutEffect(() => {
    const room = page.current;
    if (!room) return;
    const fit = () => {
      const height = `${room.clientHeight}px`;
      room.style.setProperty('--app-shell-h', height);
      room.style.setProperty('--app-vvh', height);
    };
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(room);
    return () => observer.disconnect();
  }, []);
  useLayoutEffect(() => {
    if (!film) return;
    const root = page.current;
    let tries = 0;
    // Once the rows stand: the partner sees what was waiting.
    const timer = window.setInterval(() => {
      const mine = lab.get().messages.filter((each) => each.author === 'user');
      const waiting = mine.filter((each) => !lab.get().seen[each.id]);
      tries += 1;
      if (tries > 60) return window.clearInterval(timer);
      const stand = film.answer ? mine.slice(-1) : waiting;
      if (!root || stand.length === 0 || !stand.every((each) => partsOf(root, each.id))) return;
      window.clearInterval(timer);
      void document.fonts.ready.then(() =>
        window.setTimeout(() => {
          hold = film.at;
          if (film.answer) lab.answerNow(film.answer);
          else lab.markSeen(waiting.map((each) => each.id));
        }, 450),
      );
    }, 50);
    return () => window.clearInterval(timer);
  }, [film]);
  return (
    <div className="fixed inset-0 flex flex-col bg-background text-foreground">
      {film ? null : strip ?? <Strip state={state} ready={ready} />}
      {/* What the page fixes to the window (its phone surface) is fixed to this room instead. */}
      <style>{`[data-seen-room] .fixed { max-height: 100%; }${asTouch ? ' [data-seen-room] .pointer-coarse\\:opacity-100 { opacity: 1; }' : ''}`}</style>
      <div ref={page} data-seen-room="" className="relative min-h-0 flex-1 overflow-hidden" style={{ contain: 'layout' }}>
        {children}
      </div>
      <span className="sr-only" role="status" aria-live="polite">
        {state.said}
      </span>
    </div>
  );
}
