import { useCallback, useLayoutEffect, useRef, type RefObject } from 'react';
import type { InboxFilter } from '../../lib/inboxFilterMemory';
import { APP_SHELL_SCROLL_ID, writeAppShellScrollTop } from '../../lib/mobileProjectsListMemory';

type Snapshot = {
  entryKey: string;
  filter: InboxFilter;
  savedAt: number;
  scrollTop: number;
  anchors: { id: string; top: number }[];
};

// One Inbox -> Chat return, tied to its history entry, not every future visit.
// Keep only geometry and IDs; the Inbox provider already owns the loaded pages.
let saved: Snapshot | null = null;
// Entry key claimed by Inbox's row-anchored restoration so the parent AppShell
// inner-scroll hook yields instead of overwriting it on Back from Chat.
let claimedEntryKey: string | null = null;

/**
 * Returns `true` once if Inbox's own row-anchored restoration owns `entryKey`,
 * signaling `AppShell` not to fight it with generic scrollTop restoration.
 */
export function consumeInboxScrollClaim(entryKey: string): boolean {
  if (claimedEntryKey === entryKey) {
    claimedEntryKey = null;
    return true;
  }
  return saved !== null
    && saved.entryKey === entryKey
    && Date.now() - saved.savedAt <= POSITION_KEPT_MS;
}
/** An older position is no longer where the reader was: the list starts at its top. */
export const POSITION_KEPT_MS = 60 * 60 * 1000;

/** The cards on the page, conversations and to-dos: not the copies the list's motion draws of a card while it leaves or moves
 *  (`FlipList`), which are pictures of a whole row, its card included. */
const CARDS = ['data-inbox-session-id', 'data-inbox-first-letter', 'data-todo', 'data-crossed']
  .map((id) => `[${id}]:not([data-flip-ghost] *)`).join(', ');
// A to-do keeps its id when it is answered or crossed off and moves to another part of the list, where
// the place he left is not: it counts as the same card only in the same part.
const cardId = ({ dataset }: HTMLElement) => {
  if (dataset.inboxSessionId) return `session ${dataset.inboxSessionId}`;
  if (dataset.inboxFirstLetter) return `first-letter ${dataset.inboxFirstLetter}`;
  if (dataset.todo) return `${dataset.todoAnswered === undefined ? 'todo' : 'answered'} ${dataset.todo}`;
  return `crossed ${dataset.crossed}`;
};

function scrollOwner(root: HTMLElement): HTMLElement | null {
  const shell = root.closest<HTMLElement>(`#${APP_SHELL_SCROLL_ID}`);
  return shell && getComputedStyle(shell).overflowY !== 'visible'
    ? shell
    : root.ownerDocument.scrollingElement as HTMLElement | null;
}

function viewportTop(owner: HTMLElement): number {
  return owner === owner.ownerDocument.scrollingElement ? 0 : owner.getBoundingClientRect().top;
}

/** The row of this to-do in the middle of the list, if it is not in sight already. False while it is not drawn yet. */
export function bringTodoIntoSight(root: HTMLElement | null, todoId: string): boolean {
  const owner = root && scrollOwner(root);
  const row = root && Array.from(root.querySelectorAll<HTMLElement>('[data-todo]:not([data-flip-ghost] *)'))
    .find((each) => each.dataset.todo === todoId);
  if (!owner || !row) return false;
  const rect = row.getBoundingClientRect();
  const offset = rect.top - viewportTop(owner);
  const height = owner.clientHeight;
  // The phone's bar lies over the last of the list.
  if (offset < 0 || offset + rect.height > height * 0.8) writeAppShellScrollTop(owner, Math.max(0, owner.scrollTop + offset - (height - rect.height) / 2));
  return true;
}

export function useInboxScrollRestoration(
  rootRef: RefObject<HTMLDivElement | null>,
  entryKey: string,
  filter: InboxFilter,
  /** What the list is drawn from: a new value means its rows may have arrived. */
  rows: unknown,
) {
  const pending = useRef(saved);

  useLayoutEffect(() => {
    const snapshot = pending.current;
    if (!snapshot) return;
    if (snapshot.entryKey !== entryKey || snapshot.filter !== filter
      || Date.now() - snapshot.savedAt > POSITION_KEPT_MS) {
      pending.current = null;
      if (claimedEntryKey === entryKey) claimedEntryKey = null;
      return;
    }
    claimedEntryKey = entryKey;
    const root = rootRef.current;
    const owner = root && scrollOwner(root);
    if (!root || !owner) return;

    const restore = () => {
      if (pending.current !== snapshot) return;
      const cards = new Map(Array.from(root.querySelectorAll<HTMLElement>(CARDS))
        .map((row) => [cardId(row), row]));
      // A returning route may paint before its cached/reconciled rows arrive.
      // Do not consume the position while the content is still empty.
      if (cards.size === 0) return;
      const anchor = snapshot.anchors.find(({ id }) => cards.has(id));
      const row = anchor && cards.get(anchor.id);
      const top = snapshot.scrollTop === 0 ? 0 : row && anchor
        ? owner.scrollTop + row.getBoundingClientRect().top - viewportTop(owner) - anchor.top
        : 0;
      writeAppShellScrollTop(owner, top);
      // Keep the local copy for late layout changes, but never replay this
      // consumed Chat return after another route remounts the same Inbox entry.
      if (saved === snapshot) saved = null;
    };

    restore();
    const frame = requestAnimationFrame(restore);
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(restore);
    observer?.observe(root);
    observer?.observe(owner);
    const stop = () => {
      pending.current = null;
      if (saved === snapshot) saved = null;
      observer?.disconnect();
      cancelAnimationFrame(frame);
    };
    const onDocKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Shift' || event.key === 'Control' || event.key === 'Alt' || event.key === 'Meta') return;
      stop();
    };
    const ownerInputs = ['wheel', 'touchstart', 'pointerdown'] as const;
    ownerInputs.forEach((event) => owner.addEventListener(event, stop, { passive: true, capture: true }));
    // Listen for keydown on the document so Space / PageDown / arrows pressed
    // while focus sits on document.body (outside <main id="app-shell-scroll">)
    // cancel ResizeObserver re-anchoring immediately after Back.
    const doc = owner.ownerDocument;
    doc.addEventListener('keydown', onDocKeyDown, { passive: true, capture: true });
    return () => {
      cancelAnimationFrame(frame);
      observer?.disconnect();
      ownerInputs.forEach((event) => owner.removeEventListener(event, stop, true));
      doc.removeEventListener('keydown', onDocKeyDown, true);
    };
  }, [entryKey, filter, rootRef, rows]);

  return useCallback(() => {
    const root = rootRef.current;
    const owner = root && scrollOwner(root);
    if (!root || !owner) return;
    const top = viewportTop(owner);
    const height = owner.clientHeight;
    const candidates = Array.from(root.querySelectorAll<HTMLElement>(CARDS)).map((row) => {
      const rect = row.getBoundingClientRect();
      const offset = rect.top - top;
      const bottom = rect.bottom - top;
      return {
        id: cardId(row),
        top: bottom > 0 && offset < height
          ? offset
          : Math.max(0, Math.min(offset, height - rect.height)),
        distance: bottom <= 0 ? -bottom : offset >= height ? offset - height : 0,
      };
    });
    // Prefer visible rows, then the nearest surviving neighbor if read/archive
    // updates remove every visible row while Chat is open.
    candidates.sort((a, b) => a.distance - b.distance);
    saved = {
      entryKey,
      filter,
      savedAt: Date.now(),
      scrollTop: owner.scrollTop,
      anchors: candidates.map(({ id, top: offset }) => ({ id, top: offset })),
    };
    pending.current = null;
  }, [entryKey, filter, rootRef]);
}
