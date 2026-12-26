// "Seen" (ui/design: point): the eyes on the last message of the reader's side that went out to the model. The one
// fact they tell; not that somebody works on it, nor that an answer comes. When a face appears below that message
// they slide there and become it; without one they stay.
import { useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { chatRowKind } from '../../lib/chatRowKind';
import { canAnimate, prefersReducedMotion } from '../../lib/motion';
import { HEAD_ATTRIBUTE, WORKING_ATTRIBUTE } from '../../lib/transcriptMotion';

const SIZE = 24;
const PILL = 'grid h-6 min-w-6 place-items-center rounded-full border border-edge bg-surface px-1 shadow-elevation-0';

/** The drawing alone, so that another one can take its place. */
function SeenEyes() {
  return <span className="text-[13px] leading-none">👀</span>;
}

/** On the inner top corner of the reader's bubble, straddling its edge. `live`: it has just been put there. */
export function SeenSign({ live }: { live: boolean }) {
  const { t } = useTranslation();
  const ref = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    if (!live || !canAnimate(ref.current) || prefersReducedMotion()) return;
    ref.current.animate(
      [
        { transform: 'scale(0.3) rotate(-14deg)', opacity: 0 },
        { transform: 'scale(1.15) rotate(6deg)', opacity: 1, offset: 0.55 },
        { transform: 'none', opacity: 1 },
      ],
      { duration: 340, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)', fill: 'backwards' },
    );
    // Only as it is put there: a row drawn again later brings it back still.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <span
      ref={ref}
      data-seen-sign=""
      role="img"
      aria-label={t('chat.seen')}
      className={`pointer-events-none absolute -top-3 right-[calc(100%-14px)] z-10 select-none ${PILL}`}
    >
      <SeenEyes />
    </span>
  );
}

const hasFace = (message: WorkbenchMessage) => ['agent', 'boundary', 'agentNotice'].includes(chatRowKind(message).kind);

/** The last message that went out, and the first words that came after it did. Words that stand below it but were
 *  written before it went out answer something else: the partner was still at them when it was sent. */
export function seenIn(messages: readonly WorkbenchMessage[]): { id: string; answer: string | null } | null {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const { id, seen_at: seenAt } = messages[index];
    if (!seenAt) continue;
    const at = Date.parse(seenAt);
    const answer = messages.slice(index + 1).find((each) => hasFace(each) && Date.parse(each.created_at) >= at);
    return { id, answer: answer?.id ?? null };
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

/** The eyes leave their corner and become the face. They travel inside the column, so they go with it when it
 *  scrolls. `there`: the face stood there before (the working bubble's), so it is not hidden until they arrive. */
function slide(column: HTMLElement, from: { x: number; y: number }, sign: HTMLElement, face: HTMLElement, there: boolean) {
  const to = placeIn(face, column);
  if (!to || !canAnimate(face) || prefersReducedMotion()) return;
  const ghost = document.createElement('span');
  ghost.className = `pointer-events-none absolute z-20 ${PILL}`;
  ghost.setAttribute('aria-hidden', 'true');
  ghost.style.left = `${from.x - SIZE / 2}px`;
  ghost.style.top = `${from.y - SIZE / 2}px`;
  ghost.append(...Array.from(sign.childNodes, (node) => node.cloneNode(true)));
  column.appendChild(ghost);
  const arrived = `translate(${to.x - from.x}px, ${to.y - from.y}px) scale(${face.offsetWidth / SIZE || 1})`;
  if (!there) face.animate([{ opacity: 0 }, { opacity: 0, offset: 0.8 }, { opacity: 1 }], { duration: 390, fill: 'backwards' });
  const run = ghost.animate(
    [
      { transform: 'none', opacity: 1, easing: 'cubic-bezier(0.4, 0, 0.2, 1)' },
      { transform: arrived, opacity: 1, offset: 0.8 },
      { transform: arrived, opacity: 0 },
    ],
    { duration: 390, fill: 'forwards' },
  );
  void run.finished.then(() => ghost.remove(), () => ghost.remove());
}

/**
 * Which row wears the sign, and its way into the face that appears. `working`: the working bubble stands at the tail.
 * `isLive`: the message came in while the reader looks; what a read brings changes nothing before his eyes.
 */
export function useSeenSign({ sessionId, messages, working, isLive, columnRef }: {
  sessionId: string;
  messages: readonly WorkbenchMessage[];
  working: boolean;
  isLive: (id: string) => boolean;
  columnRef: RefObject<HTMLElement | null>;
}): { id: string | null; live: boolean } {
  const seen = seenIn(messages);
  const open = seen && !seen.answer ? seen.id : null;
  // A working bubble that comes after the eyes takes them in, for as long as it stands.
  const [bubble, setBubble] = useState<{ session: string; working: boolean; took: string | null }>({ session: sessionId, working, took: null });
  if (bubble.session !== sessionId || bubble.working !== working) {
    setBubble({ session: sessionId, working, took: bubble.session === sessionId && working && open && isLive(open) ? open : null });
  }
  const id = open && open !== bubble.took ? open : null;

  // What the last commit showed: the sign, the bubble it stood on, and whether the working bubble's face was there.
  const shown = useRef<{ session: string; id: string | null; sign: HTMLElement | null; bubble: HTMLElement | null; working: boolean } | null>(null);
  const answer = seen?.answer ?? null;
  useLayoutEffect(() => {
    const column = columnRef.current;
    const row = (each: string) => column?.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(each)}"]`) ?? null;
    const before = shown.current;
    const sign = id ? row(id)?.querySelector<HTMLElement>('[data-seen-sign]') ?? null : null;
    shown.current = { session: sessionId, id, sign, bubble: sign?.parentElement ?? null, working };
    if (!column || !before?.id || !before.sign || !before.bubble || before.session !== sessionId || before.id === id) return;
    let goal: Element | null = null;
    if (answer && isLive(answer)) goal = row(answer);
    else if (bubble.took === before.id) goal = column.querySelector(`[${WORKING_ATTRIBUTE}]`);
    const face = goal?.querySelector(`[${HEAD_ATTRIBUTE}]`)?.firstElementChild;
    const middle = placeIn(before.bubble, column);
    if (!(face instanceof HTMLElement) || !middle) return;
    const corner = { x: middle.x - before.bubble.offsetWidth / 2 + 14 - SIZE / 2, y: middle.y - before.bubble.offsetHeight / 2 };
    slide(column, corner, before.sign, face, answer !== null && before.working);
  }, [sessionId, id, answer, working, bubble.took, isLive, columnRef]);
  return { id, live: id !== null && isLive(id) };
}
