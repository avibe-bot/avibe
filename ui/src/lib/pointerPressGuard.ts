// A touch click goes to whatever lies under the finger when it is LIFTED, even to a button
// that was not there when the finger went down (verified in Chromium). Remember which
// `[data-press-guard]` target the last pointer/touch press began on, and ignore a pointer
// click (`detail > 0`) that lands on a different target within 2s. Keyboard (`detail === 0`)
// and assistive-technology activations always count.

const PRESS_WINDOW_MS = 2000;

let lastPress: { target: string | null; at: number } | null = null;
let installed = false;

function recordPress(target: EventTarget | null): void {
  const el = target instanceof Element ? target.closest('[data-press-guard]') : null;
  lastPress = {
    target: el?.getAttribute('data-press-guard') ?? null,
    at: performance.now(),
  };
}

function ensureInstalled(): void {
  if (installed || typeof document === 'undefined') return;
  installed = true;
  document.addEventListener('pointerdown', (event) => recordPress(event.target), true);
  document.addEventListener('touchstart', (event) => recordPress(event.target), { capture: true, passive: true });
}

ensureInstalled();

/** True when a pointer/touch click landed on a different button or question than where the press began. */
export function pressBeganElsewhere(event: { detail: number }, expectedTarget: string): boolean {
  ensureInstalled();
  return (
    event.detail > 0
    && lastPress !== null
    && performance.now() - lastPress.at < PRESS_WINDOW_MS
    && lastPress.target !== expectedTarget
  );
}
