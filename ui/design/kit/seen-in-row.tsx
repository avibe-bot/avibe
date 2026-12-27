// A proposal laid over the shipped rows, not a row of its own: the eyes of the chat (`Drawing`, the set's still
// drawing) in the place of the unread count, on the rows a frame names. The shipped `TopicRow`, `InboxRow` and
// `SidebarTopicRow` are drawn as they are; a builder gives them the fact and puts the eyes where `TopicCount` stands.
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

import { Drawing } from '@/components/workbench/EmojiDrawing';
import { SEEN_EYES } from '@/components/workbench/useSeenSign';

/** The end of a row's first line, where its count stands. */
function endOf(row: HTMLElement): HTMLElement | null {
  // The two-line row of the topic list and the Inbox (`ConversationRowBody`): the first line of its text column.
  const line = row.querySelector<HTMLElement>(':scope > span.flex-col > span:first-child');
  if (line) return line;
  // The one-line row of the desktop sidebar: the marks at its right end, or the end of the row itself.
  return row.querySelector<HTMLElement>('[data-topic-rest-end]') ?? row.querySelector<HTMLElement>(':scope > button');
}

/** White eyes on a dark row are the brightest thing in it: there they stand back a little, so that a count still
 *  catches the eye first. On a light row they are quiet as they are. */
const WEIGHT = '[[data-theme=dark]_&]:opacity-80';

/** `eyes`: the rows that carry them, by Session id, and the size they are drawn at (a negative size: at full
 *  weight on dark too, for comparing). */
export function EyesInRows({ eyes, children }: { eyes: Record<string, number>; children: ReactNode }) {
  const root = useRef<HTMLDivElement>(null);
  const [slots, setSlots] = useState<{ el: HTMLElement; size: number }[]>([]);
  useLayoutEffect(() => {
    const home = root.current;
    if (!home) return;
    const place = () => {
      const found: { el: HTMLElement; size: number }[] = [];
      for (const [id, size] of Object.entries(eyes)) {
        const rows = home.querySelectorAll<HTMLElement>(`[data-topic="${id}"], [data-inbox-session-id="${id}"]`);
        for (const row of rows) {
          let el = row.querySelector<HTMLElement>('[data-seen-in-row]');
          if (!el) {
            const end = endOf(row);
            if (!end) continue;
            el = document.createElement('span');
            el.dataset.seenInRow = '';
            el.className = 'pointer-events-none flex shrink-0 items-center';
            end.appendChild(el);
          }
          found.push({ el, size });
        }
      }
      setSlots((had) => (had.length === found.length && had.every((each, index) => each.el === found[index].el) ? had : found));
    };
    place();
    const observer = new MutationObserver(place);
    observer.observe(home, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [eyes]);
  return (
    <div ref={root} className="contents">
      {children}
      {slots.map(({ el, size }) =>
        createPortal(
          // The chat turns the eyes to the words on their right; in a row the words are on their left.
          <span data-seen-eyes="" aria-hidden="true" className={`grid -scale-x-100 place-items-center ${size > 0 ? WEIGHT : ''}`}>
            <Drawing emoji={SEEN_EYES} size={Math.abs(size)} />
          </span>,
          el,
        ),
      )}
    </div>
  );
}
