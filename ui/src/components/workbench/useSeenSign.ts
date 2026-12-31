// Which message of the chat wears the eyes, and their way into the face that answers it.
import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { hasFace, seenChats } from '../../lib/seenChats';
import { turnsOnAs } from '../../lib/emojiMotion';
import { canAnimate, prefersReducedMotion } from '../../lib/motion';
import { HEAD_ATTRIBUTE, WORKING_ATTRIBUTE } from '../../lib/transcriptMotion';
import { timestampOrderTimeMs } from '../../lib/transcriptOrder';
import { cn } from '../../lib/utils';

const SIZE = 24;
const SLIDE_MS = 390;
const LEAVE_MS = 380;
export const SEEN_EYES = '👀';
/** The room the sign takes, on its bubble and on its way, and what it stands on there. */
export const SEEN_PLACE = 'flex h-6 min-w-6 items-center justify-center border border-transparent px-1';
export const SEEN_CAPSULE = 'rounded-full border border-edge bg-surface shadow-elevation-0';

type Seen = { id: string; at: string; waits: boolean; answer: string | null; over: boolean; liked: boolean };

/** The last message the instance has, and the first words that came after it was taken in. Words that stand below it but
 *  were written before that answer something else: the partner was still at them when it was sent. `later`: since when a
 *  message of his that stands outside the transcript has the eyes. */
export function seenIn(messages: readonly WorkbenchMessage[], later: string | null = null): Seen | null {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const { id, seen_at: seenAt, seen_waits: waits = false, seen_over: over = false, reactions } = messages[index];
    if (!seenAt) continue;
    if (later && later > seenAt) return null;
    const at = timestampOrderTimeMs(seenAt);
    const answer = waits ? undefined : messages.slice(index + 1).find((each) => hasFace(each) && timestampOrderTimeMs(each.created_at) >= at);
    return { id, at: seenAt, waits, answer: answer?.id ?? null, over, liked: Boolean(reactions?.some((each) => each.by === 'agent')) };
  }
  return null;
}

/** Where `el` stands inside `home` by the layout: a row still on its way in does not move the place. */
function placeIn(el: HTMLElement, home: HTMLElement): { x: number; y: number } | null {
  let [x, y] = [0, 0];
  let at: HTMLElement | null = el;
  while (at && at !== home) {
    x += at.offsetLeft;
    y += at.offsetTop;
    at = at.offsetParent as HTMLElement | null;
  }
  return at === home ? { x: x + el.offsetWidth / 2, y: y + el.offsetHeight / 2 } : null;
}

/** The eyes as they were, on their own inside the column. */
function ghostOf(column: HTMLElement, sign: HTMLElement, from: { x: number; y: number }): HTMLElement {
  const ghost = document.createElement('span');
  ghost.className = cn('pointer-events-none absolute z-20', SEEN_PLACE, SEEN_CAPSULE);
  ghost.setAttribute('aria-hidden', 'true');
  ghost.style.left = `${from.x - SIZE / 2}px`;
  ghost.style.top = `${from.y - SIZE / 2}px`;
  ghost.append(...Array.from(sign.childNodes, (node) => node.cloneNode(true)));
  column.appendChild(ghost);
  const [eyes, stood] = [ghost, sign].map((each) => each.querySelector<HTMLElement>('[data-drawing]'));
  if (eyes && stood) turnsOnAs(eyes, stood);
  return ghost;
}

/** Nothing came of the message: they blink once and are gone. Beside an emoji of his they just go. */
function leave(column: HTMLElement, from: { x: number; y: number }, sign: HTMLElement, bubble: HTMLElement): () => void {
  if (!canAnimate(column) || prefersReducedMotion() || bubble.querySelector('[data-reaction]')) return () => undefined;
  const ghost = ghostOf(column, sign, from);
  const eyes = ghost.firstElementChild;
  eyes?.animate([{ transform: 'none' }, { transform: 'scaleY(0.08)' }, { transform: 'none' }], { duration: 170, easing: 'ease-in-out' });
  const run = ghost.animate([{ opacity: 1 }, { opacity: 1, offset: 0.5 }, { opacity: 0 }], { duration: LEAVE_MS, fill: 'forwards' });
  void run.finished.then(() => ghost.remove(), () => ghost.remove());
  return () => ghost.remove();
}

/** The eyes leave their corner and become the face. They travel inside the column, so they go with it when it
 *  scrolls. `there`: the face stood there before (the working bubble's), so it is not hidden until they arrive.
 *  Returns how to end it at once. */
function slide(column: HTMLElement, from: { x: number; y: number }, sign: HTMLElement, face: HTMLElement, there: boolean): () => void {
  const to = placeIn(face, column);
  if (!to || !canAnimate(face) || prefersReducedMotion()) return () => undefined;
  const ghost = ghostOf(column, sign, from);
  const arrived = `translate(${to.x - from.x}px, ${to.y - from.y}px) scale(${face.offsetWidth / SIZE || 1})`;
  // The face comes as the eyes arrive, and so does the name beside it, whose place they cross.
  if (!there) {
    for (const each of Array.from(face.parentElement?.children ?? [])) {
      each.animate([{ opacity: 0 }, { opacity: 0, offset: 0.8 }, { opacity: 1 }], { duration: SLIDE_MS, fill: 'backwards' });
    }
  }
  const run = ghost.animate(
    [
      { transform: 'none', opacity: 1, easing: 'cubic-bezier(0.4, 0, 0.2, 1)' },
      { transform: arrived, opacity: 1, offset: 0.8 },
      { transform: arrived, opacity: 0 },
    ],
    { duration: SLIDE_MS, fill: 'forwards' },
  );
  void run.finished.then(() => ghost.remove(), () => ghost.remove());
  return () => ghost.remove();
}

/**
 * Which row wears the sign, and its way into the face that appears. `working`: the working bubble stands at the tail.
 * `atWork`: a Turn runs, whatever shows it.
 * `isLive`: the message came in while the reader looks; what a read brings changes nothing before his eyes.
 * `toTheEnd`: the loaded messages reach the latest one. A window of older ones may lack the answer: no sign there.
 * `later`: as in `seenIn`. `known`: the messages are the instance's own, not what this device kept of them.
 */
export function useSeenSign({ sessionId, messages, toTheEnd, known = false, later = null, working, atWork = working, isLive, columnRef }: {
  sessionId: string;
  messages: readonly WorkbenchMessage[];
  toTheEnd: boolean;
  known?: boolean;
  later?: string | null;
  working: boolean;
  atWork?: boolean;
  isLive: (id: string) => boolean;
  columnRef: RefObject<HTMLElement | null>;
}): { id: string | null; live: boolean } {
  const seen = toTheEnd ? seenIn(messages, later) : null;
  const open = seen && !seen.answer && !seen.over ? seen.id : null;
  // An open chat knows best how it stands, and its row in the lists says the same.
  const stands = open && !seen!.liked ? seen!.at : later;
  const waits = open ? seen!.waits : later !== null;
  const tells = known && toTheEnd;
  useEffect(() => {
    if (tells) seenChats.shown(sessionId, stands, waits, atWork);
  }, [sessionId, tells, stands, waits, atWork]);
  // A working bubble that comes after the message was taken in takes the eyes in, for as long as it stands.
  const [bubble, setBubble] = useState<{ session: string; working: boolean; took: string | null }>({ session: sessionId, working, took: null });
  if (bubble.session !== sessionId || bubble.working !== working) {
    setBubble({ session: sessionId, working, took: bubble.session === sessionId && working && open && !seen!.waits && isLive(open) ? open : null });
  }
  const id = open && open !== bubble.took ? open : null;

  // What the last commit showed: the sign, the bubble it stood on, and whether the working bubble's face was there.
  const shown = useRef<{ session: string; id: string | null; sign: HTMLElement | null; bubble: HTMLElement | null; working: boolean } | null>(null);
  const answer = seen?.answer ?? null;
  const over = seen?.over && !answer ? seen.id : null;
  const endSlide = useRef<() => void>(() => undefined);
  // The column outlives a switch to another chat; what travels in it does not.
  useLayoutEffect(() => () => endSlide.current(), [sessionId]);
  useLayoutEffect(() => {
    const column = columnRef.current;
    const row = (each: string) => column?.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(each)}"]`) ?? null;
    const before = shown.current;
    // The eyes themselves: what else stands with them on the corner stays there. Looked for with every change of the
    // messages, for an emoji of the partner takes their place.
    const sign = id ? row(id)?.querySelector<HTMLElement>('[data-eyes]') ?? null : null;
    shown.current = { session: sessionId, id, sign, bubble: sign?.closest<HTMLElement>('[data-message-marks]')?.parentElement ?? null, working };
    if (!column || !before?.id || !before.sign || !before.bubble || before.session !== sessionId || before.id === id) return;
    let goal: Element | null = null;
    if (answer && isLive(answer)) goal = row(answer);
    else if (bubble.took === before.id) goal = column.querySelector(`[${WORKING_ATTRIBUTE}]`);
    const face = goal?.querySelector(`[${HEAD_ATTRIBUTE}]`)?.firstElementChild;
    const middle = placeIn(before.bubble, column);
    const gone = !goal && over === before.id;
    if (!(gone || face instanceof HTMLElement) || !middle) return;
    const corner = { x: middle.x - before.bubble.offsetWidth / 2 + 14 - SIZE / 2, y: middle.y - before.bubble.offsetHeight / 2 };
    endSlide.current();
    if (!(face instanceof HTMLElement)) {
      endSlide.current = leave(column, corner, before.sign, before.bubble);
      return;
    }
    endSlide.current = slide(column, corner, before.sign, face, answer !== null && before.working);
  }, [sessionId, id, answer, over, working, bubble.took, messages, isLive, columnRef]);
  return { id, live: id !== null && isLive(id) };
}
