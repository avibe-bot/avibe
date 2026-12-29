/** Grace window (ms) after pointerup/touchend during which a stray synthetic click is swallowed. */
export const LONG_PRESS_CLICK_GRACE_MS = 100;

let activeDisarm: (() => void) | null = null;

/**
 * After a long press opens a sheet or menu over the finger, some engines (notably
 * Chromium/Android when the lift lands before the platform's own long-press delay)
 * synthesize a `click` on whatever control now sits under the finger (e.g. Pin).
 * Swallowing the next capture-phase `click` on `window` until the next `pointerdown`
 * / `touchstart` / `keydown` — or 100 ms after `pointerup` / `touchend` so a later
 * click without `pointerdown` (e.g. from a screen reader) still lands on the first
 * try — protects both the row link and the newly opened menu entries.
 *
 * Singleton: calling again while already armed replaces the previous guard cleanly
 * so calling from both a row long-press handler and the opened sheet never stacks
 * two listeners.
 */
export function swallowClickAfterLongPress(onDisarm?: () => void): () => void {
  if (typeof window === 'undefined') {
    onDisarm?.();
    return () => {};
  }
  activeDisarm?.();
  let active = true;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const disarm = () => {
    if (!active) return;
    active = false;
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    window.removeEventListener('click', onClickCapture, true);
    window.removeEventListener('pointerdown', disarm, true);
    window.removeEventListener('touchstart', disarm, true);
    window.removeEventListener('keydown', disarm, true);
    window.removeEventListener('pointerup', scheduleDisarm, true);
    window.removeEventListener('pointercancel', scheduleDisarm, true);
    window.removeEventListener('touchend', scheduleDisarm, true);
    window.removeEventListener('touchcancel', scheduleDisarm, true);
    if (activeDisarm === disarm) activeDisarm = null;
    onDisarm?.();
  };

  const scheduleDisarm = () => {
    if (!active || timer !== null) return;
    timer = setTimeout(disarm, LONG_PRESS_CLICK_GRACE_MS);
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
  window.addEventListener('pointerup', scheduleDisarm, true);
  window.addEventListener('pointercancel', scheduleDisarm, true);
  window.addEventListener('touchend', scheduleDisarm, true);
  window.addEventListener('touchcancel', scheduleDisarm, true);

  return disarm;
}
