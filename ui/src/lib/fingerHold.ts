/** On the document from a finger's press until it is lifted (styles: index.css). */
export const FINGER_HELD_ATTRIBUTE = 'data-finger-held';

/**
 * For controls that open nothing when held: a finger resting on one selects nothing. iOS otherwise takes
 * the nearest words, those of the message above the box, and lifts an icon like a picture. Both are
 * inherited, so one row covers what is passed into it. Never around a field: iOS gives no focus to one
 * whose text cannot be selected.
 */
export const UNSELECTABLE_CONTROLS = 'select-none [-webkit-touch-callout:none]';

/** What a press is told by: a pointer event, the page's or React's. */
type Press = { pointerType: string; pointerId: number; target: EventTarget };

let release: (() => void) | null = null;

/** End any active finger-hold selection lock immediately (for example once a horizontal swipe takes over). */
export function releaseFingerHold(): void {
  release?.();
}

/**
 * For a press that opens something when it is held. iOS starts its own text selection
 * after about half a second, on whatever lies under the finger by then: a sheet the hold
 * has just opened, not the row that was pressed. So from the press until the finger is up
 * nothing on the page can be selected, but for the fields one types into.
 *
 * It must not outlast the finger. The lift is heard on the window and on what was pressed,
 * which alone hears it once it has left the page; leaving the App ends it, and so does the
 * next press. A second finger beside the first ends nothing.
 */
export function selectNothingWhileHeld({ pointerType, pointerId, target }: Press): void {
  if (pointerType !== 'touch') return;
  release?.();
  const root = document.documentElement;
  const listening = new AbortController();
  const lifted = () => {
    listening.abort();
    if (release === lifted) release = null;
    root.removeAttribute(FINGER_HELD_ATTRIBUTE);
  };
  const endsOn = (where: EventTarget, type: string, ends: (event: Event) => boolean = () => true) => {
    where.addEventListener(type, (event) => { if (ends(event)) lifted(); }, { capture: true, passive: true, signal: listening.signal });
  };
  release = lifted;
  root.setAttribute(FINGER_HELD_ATTRIBUTE, '');
  for (const where of [window, target]) {
    endsOn(where, 'touchend', (event) => !((event as TouchEvent).touches?.length > 0));
    endsOn(where, 'touchcancel');
  }
  endsOn(window, 'pointerup', (event) => (event as PointerEvent).pointerId === pointerId);
  endsOn(window, 'pointerdown', (event) => (event as PointerEvent).isPrimary !== false);
  // The window's own: the focus moving inside the page, as into an opened sheet, passes here too.
  endsOn(window, 'blur', (event) => event.target === event.currentTarget);
  endsOn(document, 'visibilitychange');
}
