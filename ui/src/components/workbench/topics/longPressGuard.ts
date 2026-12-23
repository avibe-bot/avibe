/**
 * After a long press opens a sheet or menu over the finger, some engines (notably
 * Chromium/Android when the lift lands before the platform's own long-press delay)
 * synthesize a `click` on whatever control now sits under the finger (e.g. Pin).
 * Swallowing the next capture-phase `click` on `window` until the next `pointerdown`
 * / `touchstart` protects both the row link and the newly opened menu entries.
 */
export function swallowClickAfterLongPress(): () => void {
  if (typeof window === 'undefined') return () => {};
  let active = true;

  const disarm = () => {
    if (!active) return;
    active = false;
    window.removeEventListener('click', onClickCapture, true);
    window.removeEventListener('pointerdown', disarm, true);
    window.removeEventListener('touchstart', disarm, true);
  };

  const onClickCapture = (event: MouseEvent) => {
    event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation();
    disarm();
  };

  window.addEventListener('click', onClickCapture, true);
  window.addEventListener('pointerdown', disarm, true);
  window.addEventListener('touchstart', disarm, true);

  return disarm;
}
