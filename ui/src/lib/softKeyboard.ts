import { filesFromClipboard } from './clipboardFiles';
import { isComposingKey } from './imeComposition';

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

export interface CarrySoftKeyboardOptions {
  targetKey?: string | null;
  onAbandon?: (text: string) => void;
}

interface ActiveCarrier {
  shield: HTMLDivElement;
  field: HTMLTextAreaElement;
  targetKey: string | null;
  onAbandon?: (text: string) => void;
  composing: boolean;
  timer: ReturnType<typeof setTimeout> | null;
  pendingTake: ((text: string) => void) | null;
  onPopState: () => void;
}

const CARRIER_TIMEOUT_MS = 3_000;
let carrier: ActiveCarrier | null = null;

function clearEditableSelection(): void {
  const selection = typeof window !== 'undefined' ? window.getSelection?.() : null;
  if (!selection || selection.rangeCount === 0) return;
  const anchor = selection.anchorNode ?? selection.getRangeAt(0).startContainer;
  const el = anchor instanceof Element ? anchor : anchor?.parentElement ?? null;
  const ce = el?.closest('[contenteditable]') ?? null;
  if (el && (isTextField(el) || (ce !== null && ce.getAttribute('contenteditable') !== 'false'))) {
    selection.removeAllRanges();
  }
}

function finishCarrier(active: ActiveCarrier, handoff?: (text: string) => void): void {
  if (carrier !== active) return;
  const text = active.field.value;
  carrier = null;
  active.pendingTake = null;
  if (active.timer !== null) clearTimeout(active.timer);
  if (typeof window !== 'undefined') window.removeEventListener('popstate', active.onPopState);
  if (handoff) {
    // Keep `field` connected and focused until `handoff` moves focus synchronously (no iOS keyboard blink).
    try { handoff(text); } finally { active.shield.remove(); }
  } else {
    active.shield.remove();
    if (text.length > 0) active.onAbandon?.(text);
  }
}

/** True while a carried-keyboard shield is active across a new-topic transition. */
export function isKeyboardCarried(): boolean {
  return carrier !== null;
}

/** Release the active carrier without handing off, preserving buffered text via `onAbandon`. */
export function abandonCarriedKeyboard(options?: { onlyIfOtherThan?: string | null }): void {
  if (!carrier) return;
  if (options?.onlyIfOtherThan !== undefined && carrier.targetKey !== null && carrier.targetKey === options.onlyIfOtherThan) {
    return;
  }
  finishCarrier(carrier);
}

/** Place one transparent full-window shield holding a hidden textarea within the tap that opens a
 *  new topic: raises the phone keyboard inside the tap, blocks stray clicks/drops/shortcuts from
 *  the old chat on every device, and buffers typed text until `takeCarriedKeyboard` (or Escape /
 *  Back / 3 s) ends it. */
export function carrySoftKeyboard(options?: CarrySoftKeyboardOptions): void {
  if (typeof document === 'undefined') return;
  if (carrier) finishCarrier(carrier);

  const shield = document.createElement('div');
  shield.setAttribute('aria-hidden', 'true');
  shield.setAttribute('data-keyboard-carrier-shield', 'true');
  shield.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:transparent;touch-action:none';

  const field = document.createElement('textarea');
  field.tabIndex = -1;
  field.rows = 1;
  field.setAttribute('aria-hidden', 'true');
  field.setAttribute('data-keyboard-carrier', 'true');
  field.setAttribute('autocomplete', 'off');
  // 16px: a smaller font makes iOS zoom in on focus.
  field.style.cssText = 'position:fixed;left:0;bottom:0;width:1px;height:1px;opacity:0;border:0;padding:0;font-size:16px;pointer-events:none;resize:none;overflow:hidden';
  shield.append(field);

  const onPopState = () => { if (carrier === active) finishCarrier(active); };
  const active: ActiveCarrier = {
    shield, field, targetKey: options?.targetKey ?? null, onAbandon: options?.onAbandon,
    composing: false, timer: null, pendingTake: null, onPopState,
  };

  const deliverPending = () => {
    if (carrier !== active || !active.pendingTake) return false;
    active.composing = false;
    finishCarrier(active, active.pendingTake);
    return true;
  };
  const absorbPointer = (event: Event) => {
    if (carrier !== active || deliverPending()) return;
    event.preventDefault();
    event.stopPropagation();
    if (document.activeElement !== field) field.focus({ preventScroll: true });
  };
  const absorbDrag = (event: DragEvent) => {
    if (carrier !== active) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.type === 'dragover' && event.dataTransfer) event.dataTransfer.dropEffect = 'none';
  };
  shield.addEventListener('keydown', (event) => {
    if (carrier !== active) return;
    // Stop old-chat window shortcuts; browser-native defaults still run unless prevented below.
    event.stopPropagation();
    if (isComposingKey(event) || active.composing) return;
    if (event.key === 'Enter' && !event.shiftKey && !isSoftKeyboardOpen()) event.preventDefault();
    else if (event.key === 'Escape') {
      event.preventDefault();
      if (!deliverPending()) finishCarrier(active);
    }
  });
  shield.addEventListener('paste', (event) => {
    if (carrier !== active) return;
    event.stopPropagation();
    if (filesFromClipboard(event.clipboardData).length > 0) event.preventDefault();
  });
  for (const type of ['pointerdown', 'mousedown', 'click', 'touchstart', 'contextmenu'] as const) {
    shield.addEventListener(type, absorbPointer);
  }
  for (const type of ['dragenter', 'dragover', 'drop'] as const) {
    shield.addEventListener(type, absorbDrag);
  }
  field.addEventListener('compositionstart', () => { active.composing = true; });
  field.addEventListener('compositionend', () => { active.composing = false; deliverPending(); });
  field.addEventListener('blur', deliverPending);
  // Bubble-phase popstate: real Back drops the shield, while useSheetBackClose stops its own rewind in capture.
  if (typeof window !== 'undefined') window.addEventListener('popstate', onPopState);

  // WebKit can keep window.getSelection() inside the previous contenteditable composer; clear it first.
  clearEditableSelection();
  document.body.append(shield);
  carrier = active;
  field.focus({ preventScroll: true });
  active.timer = setTimeout(() => {
    active.timer = null;
    if (carrier === active && !active.pendingTake) finishCarrier(active);
  }, CARRIER_TIMEOUT_MS);
}

/** Hand a carried keyboard and buffered text to the destination field while the carrier is still
 *  focused (no phone keyboard blink), or defer until `compositionend` while an IME is composing. */
export function takeCarriedKeyboard(
  handoff: (text: string) => void,
  options?: { targetKey?: string | null },
): { taken: boolean; cancel?: () => void } {
  if (!carrier) return { taken: false };
  const active = carrier;
  if (active.targetKey !== null && options?.targetKey !== undefined && options.targetKey !== active.targetKey) {
    finishCarrier(active);
    return { taken: false };
  }
  if (active.composing) {
    active.pendingTake = handoff;
    return {
      taken: true,
      cancel: () => {
        if (carrier === active && active.pendingTake === handoff) {
          active.pendingTake = null;
          if (active.timer === null) finishCarrier(active);
        }
      },
    };
  }
  finishCarrier(active, handoff);
  return { taken: true };
}
