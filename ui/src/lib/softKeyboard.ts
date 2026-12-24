// Cross-platform "is the on-screen keyboard open?" check.
//
// It must work whether the keyboard OVERLAYS the viewport (iOS Safari: window
// .innerHeight stays full, only visualViewport.height shrinks) OR RESIZES it
// (Android Chrome with interactive-widget=resizes-content: innerHeight AND
// visualViewport.height shrink together, so an innerHeight−visualViewport delta
// reads ~0 — https://developer.chrome.com/blog/viewport-resize-behavior/). The
// signal that survives both is the visual-viewport height vs the LARGEST height
// seen while no keyboard was up (the "resting" height): the keyboard only ever
// shrinks the visible viewport, and by far more than address-bar show/hide.

let restingHeight = 0;

// True when a text field is focused — i.e. the soft keyboard could be up — so the
// resize handler knows whether a shrink is "keyboard" or just a window/orientation
// change.
function isEditableFocused(): boolean {
  const el = typeof document !== 'undefined' ? (document.activeElement as HTMLElement | null) : null;
  return isTextField(el);
}

/** A field the on-screen keyboard types into: an input, a textarea, or rich
 *  text (the chat composer is a contenteditable editor). */
export function isTextField(el: Element | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || el.isContentEditable;
}

if (typeof window !== 'undefined' && window.visualViewport) {
  const vv = window.visualViewport;
  // Initialised at module load (app start, keyboard closed) → a keyboard-free baseline.
  restingHeight = vv.height;
  vv.addEventListener('resize', () => {
    // While NO text field is focused the keyboard is closed, so the current height
    // IS the resting baseline — this recomputes it on window resize / orientation
    // change / address-bar show-hide (so a shrunk desktop window doesn't read as a
    // keyboard). While a field is focused, only let the baseline grow (address bar
    // hiding); never let the keyboard itself lower it.
    if (!isEditableFocused() || vv.height > restingHeight) restingHeight = vv.height;
  });
}

// ~250–300px keyboard vs ~60–100px address-bar variation → a 150px floor cleanly
// separates "keyboard up" from address-bar collapse/expand.
export const SOFT_KEYBOARD_MIN_DELTA = 150;

// Only touch-capable devices have an on-screen keyboard. Gating on this keeps
// isSoftKeyboardOpen() false on desktop regardless of window resizes (so Enter
// always sends there — no false positives from a shorter window), while a
// hardware keyboard on a touch device still reads false because it doesn't shrink
// the viewport. So the resting-height heuristic only ever runs where a soft
// keyboard can actually exist.
const isTouchDevice = typeof navigator !== 'undefined' && navigator.maxTouchPoints > 0;

export function isSoftKeyboardOpen(): boolean {
  if (!isTouchDevice || typeof window === 'undefined' || !window.visualViewport) return false;
  const vv = window.visualViewport;
  // vv.height (and so the resting-height delta) is in CSS px, which pinch-zoom
  // shrinks by ~1/scale — but the OS keyboard occupies a fixed slice of the physical
  // screen, so at scale > 1 the measured delta reads ~keyboardCssPx/scale and can dip
  // under the fixed threshold while the keyboard is genuinely open (e.g. iPad: zoom,
  // then focus a field). Multiply the delta back up by scale to compare in unzoomed
  // CSS px; at scale 1 this is a no-op, so non-zoomed behavior is unchanged.
  return (restingHeight - vv.height) * vv.scale > SOFT_KEYBOARD_MIN_DELTA;
}

/** Close the on-screen keyboard once typing is done (a message was sent): the
 *  focused text field gives up focus. Only while a soft keyboard is open, so a
 *  desktop, or a tablet typing on a hardware keyboard, keeps its field focused.
 *  Returns whether it closed one. */
export function dismissSoftKeyboard(): boolean {
  if (!isSoftKeyboardOpen()) return false;
  const el = document.activeElement;
  if (!isTextField(el)) return false;
  (el as HTMLElement).blur();
  return true;
}

// True on devices with an on-screen keyboard (touch). Callers gate on this to
// avoid auto-focusing inputs where focusing would pop the soft keyboard (e.g.
// opening a chat on mobile); "desktop only" is ``!isTouchCapableDevice()``.
export function isTouchCapableDevice(): boolean {
  return isTouchDevice;
}

let carrier: HTMLInputElement | null = null;

function dropCarrier(): void {
  carrier?.remove();
  carrier = null;
}

/** Raise the on-screen keyboard within a tap that leads to a page whose own field is not there
 *  yet: iOS raises it for no focus outside the tap. An unseen field holds it until the page calls
 *  `takeCarriedKeyboard`, or for a while if none does. Does nothing without a touch screen. */
export function carrySoftKeyboard(): void {
  if (!isTouchDevice || typeof document === 'undefined') return;
  dropCarrier();
  const field = document.createElement('input');
  field.type = 'text';
  field.tabIndex = -1;
  field.setAttribute('aria-hidden', 'true');
  // 16px: a smaller font makes iOS zoom in on focus.
  field.style.cssText = 'position:fixed;left:0;bottom:0;width:1px;height:1px;opacity:0;border:0;padding:0;font-size:16px;pointer-events:none';
  document.body.append(field);
  carrier = field;
  field.focus({ preventScroll: true });
  setTimeout(() => {
    if (carrier === field) dropCarrier();
  }, 15_000);
}

/** Hand a carried keyboard to the page's field: `focus` runs while the keyboard is still held.
 *  Returns false, and runs nothing, when none was carried. */
export function takeCarriedKeyboard(focus: () => void): boolean {
  if (!carrier) return false;
  focus();
  dropCarrier();
  return true;
}
