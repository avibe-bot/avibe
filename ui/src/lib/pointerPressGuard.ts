// A touch click goes to whatever lies under the finger when it is LIFTED, even to a button
// that was not there when the finger went down (verified in Chromium). Remember which
// `[data-press-guard]` target the active pointer/touch press began on, keep it valid without
// time limit while the press lasts, and start the post-lift click window when the press ends
// (`pointerup`, `pointercancel`, `touchend`, `touchcancel`). Keyboard (`detail === 0`) and
// assistive-technology activations always count.

const POST_LIFT_WINDOW_MS = 2000;

interface RecordedPress {
  target: string | null;
  releasedAt: number | null;
}

let lastPress: RecordedPress | null = null;
let installed = false;

function recordPressStart(target: EventTarget | null): void {
  const el = target instanceof Element ? target.closest('[data-press-guard]') : null;
  lastPress = {
    target: el?.getAttribute('data-press-guard') ?? null,
    releasedAt: null,
  };
}

function recordPressEnd(): void {
  if (lastPress && lastPress.releasedAt === null) {
    lastPress.releasedAt = performance.now();
  }
}

function ensureInstalled(): void {
  if (installed || typeof document === 'undefined') return;
  installed = true;
  document.addEventListener('pointerdown', (event) => recordPressStart(event.target), true);
  document.addEventListener('touchstart', (event) => recordPressStart(event.target), { capture: true, passive: true });
  document.addEventListener('pointerup', recordPressEnd, true);
  document.addEventListener('pointercancel', recordPressEnd, true);
  document.addEventListener('touchend', recordPressEnd, { capture: true, passive: true });
  document.addEventListener('touchcancel', recordPressEnd, { capture: true, passive: true });
}

ensureInstalled();

/**
 * True when a pointer/touch click (`detail > 0`) landed on a different `[data-press-guard]`
 * target than where the press began. Active holds never expire; after lift, the press remains
 * attributable for {@link POST_LIFT_WINDOW_MS}.
 */
export function pressBeganElsewhere(event: { detail: number }, expectedTarget: string): boolean {
  ensureInstalled();
  if (event.detail <= 0 || lastPress === null) return false;
  if (lastPress.releasedAt !== null && performance.now() - lastPress.releasedAt >= POST_LIFT_WINDOW_MS) {
    return false;
  }
  return lastPress.target !== expectedTarget;
}
