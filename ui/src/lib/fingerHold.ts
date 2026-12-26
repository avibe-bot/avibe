/** On the document from a finger's press until it is lifted (styles: index.css). */
export const FINGER_HELD_ATTRIBUTE = 'data-finger-held';

let release: (() => void) | null = null;

/**
 * For a press that opens something when it is held. iOS starts its own text selection
 * after about half a second, on whatever lies under the finger by then: a sheet the hold
 * has just opened, not the row that was pressed. So from the press until the finger is up
 * nothing on the page can be selected. Not for a field one types into, which iOS does not
 * focus while its text cannot be selected.
 *
 * The lift is heard on the window, and the next press ends it too, so that a lift the page
 * never heard (its target was removed) cannot leave the page unselectable.
 */
export function selectNothingWhileHeld(pointerType: string): void {
  if (pointerType !== 'touch') return;
  release?.();
  const root = document.documentElement;
  const ends = ['touchend', 'touchcancel', 'pointerup', 'pointerdown'] as const;
  const lifted = () => {
    for (const type of ends) window.removeEventListener(type, lifted, true);
    if (release === lifted) release = null;
    root.removeAttribute(FINGER_HELD_ATTRIBUTE);
  };
  release = lifted;
  root.setAttribute(FINGER_HELD_ATTRIBUTE, '');
  for (const type of ends) window.addEventListener(type, lifted, true);
}
