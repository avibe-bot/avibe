let activeDisarm: (() => void) | null = null;

/**
 * After a long press opens a sheet or menu over the finger, some engines (notably
 * Chromium/Android when the lift lands before the platform's own long-press delay)
 * synthesize a `click` on whatever control now sits under the finger (e.g. Pin).
 * Swallowing the next capture-phase `click` on `window` until the next `pointerdown`
 * / `touchstart` / `keydown` protects both the row link and the newly opened menu entries.
 *
 * Singleton: calling again while already armed replaces the previous guard cleanly
 * so calling from both a row long-press handler and the opened sheet never stacks
 * two listeners.
 */
export function swallowClickAfterLongPress(): () => void {
  if (typeof window === 'undefined') return () => {};
  activeDisarm?.();
  let active = true;

  const disarm = () => {
    if (!active) return;
    active = false;
    window.removeEventListener('click', onClickCapture, true);
    window.removeEventListener('pointerdown', disarm, true);
    window.removeEventListener('touchstart', disarm, true);
    window.removeEventListener('keydown', disarm, true);
    if (activeDisarm === disarm) activeDisarm = null;
  };

  const onClickCapture = (event: MouseEvent) => {
    event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation();
    disarm();
  };

  activeDisarm = disarm;
  window.addEventListener('click', onClickCapture, true);
  window.addEventListener('pointerdown', disarm, true);
  window.addEventListener('touchstart', disarm, true);
  window.addEventListener('keydown', disarm, true);

  return disarm;
}
