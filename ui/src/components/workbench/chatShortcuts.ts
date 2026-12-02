import { isApplePlatform } from '../../lib/platform';

// Chat-page keyboard chords, kept as pure matchers (same shape as
// apps/dockShortcuts.ts and apps/windowChords.ts) so the exactness of each chord
// is unit-testable without a DOM.

type ChordEvent = Pick<
  KeyboardEvent,
  'altKey' | 'code' | 'ctrlKey' | 'defaultPrevented' | 'metaKey' | 'shiftKey'
>;

/**
 * ⌘⇧D / Ctrl+Shift+D — archive the session the user is reading.
 *
 * Matched on ``code`` so a non-QWERTY layout still resolves the physical D, and
 * required EXACT: Alt must be clear, and the other modifier must not be held too
 * (Ctrl+⌘⇧D is somebody else's chord, not ours). The caller opens the archive
 * confirm dialog — a destructive action never fires straight off a keystroke.
 */
export function isArchiveSessionChord(event: ChordEvent): boolean {
  if (event.altKey || !event.shiftKey || event.code !== 'KeyD') return false;
  // Exactly one of meta / ctrl, so ⌘ works on macOS and Ctrl everywhere else.
  return event.metaKey !== event.ctrlKey;
}

/**
 * True when the keystroke belongs to a surface stacked ON TOP of the chat rather
 * than to the chat itself.
 *
 * The chat stays mounted under an app window (Terminal, Editor, Files…) and under
 * every dialog, so "ChatPage is mounted" is not "chat owns the keyboard": without
 * this, ⌘⇧D typed into a Terminal window or a Settings dialog would open the
 * archive prompt for whatever session happens to be behind it (Codex).
 *
 * Duck-typed on `closest` (like apps/windowChords.ts) so a non-Element target —
 * `window`, `document` — is simply not foreign, and elements from a same-origin
 * iframe realm still work.
 */
export function inForegroundSurface(el: Element | null): boolean {
  return !!el?.closest?.('[data-window-id], [data-window-owner-id], [role="dialog"], [role="alertdialog"]');
}

/**
 * True when an active shortcut-capture control or open modal dialog currently
 * owns keyboard input in the document (so conversation-level shortcuts like
 * model switching must stay out of the way).
 */
export function isConversationShortcutBlocked(
  target: Element | null,
  excludeSurfaceSelector?: string,
): boolean {
  if (typeof document === 'undefined') return false;
  if (
    target?.closest?.('[data-shortcut-capture="active"]')
    || document.activeElement?.closest?.('[data-shortcut-capture="active"]')
    || document.querySelector('[data-shortcut-capture="active"]')
  ) {
    return true;
  }
  const activeEl = document.activeElement instanceof Element ? document.activeElement : null;
  const targetOutsideOwn = !excludeSurfaceSelector || !target?.closest?.(excludeSurfaceSelector);
  const activeOutsideOwn = !excludeSurfaceSelector || !activeEl?.closest?.(excludeSurfaceSelector);
  if ((targetOutsideOwn && inForegroundSurface(target)) || (activeOutsideOwn && inForegroundSurface(activeEl))) {
    return true;
  }
  const modals = document.querySelectorAll(
    '[role="dialog"][aria-modal="true"]:not([data-window-id]), '
      + '[role="dialog"][data-state="open"]:not([data-window-id]), '
      + '[role="alertdialog"], '
      + 'dialog[open]',
  );
  for (const modal of modals) {
    if (excludeSurfaceSelector && modal.matches(excludeSurfaceSelector)) continue;
    if (modal.closest('[inert], [aria-hidden="true"]')) continue;
    if (modal.getAttribute('data-state') === 'closed') continue;
    return true;
  }
  return false;
}

/**
 * The whole window-level decision for the archive chord: it is our chord, AND the
 * keystroke belongs to the chat rather than to a surface stacked on top of it.
 * ChatPage binds this on `window` only while the session is actually archivable, so
 * a read-only or still-loading chat never consumes the browser's ⌘⇧D either.
 */
export function isArchiveSessionKeydown(event: ChordEvent, target: Element | null): boolean {
  return !event.defaultPrevented && isArchiveSessionChord(event) && !inForegroundSurface(target);
}

/** Display label for the archive chord, shown as the menu row's hint badge. */
export function archiveSessionShortcutLabel(): string {
  return isApplePlatform() ? '⇧⌘D' : 'Ctrl+Shift+D';
}

/**
 * ⌘F on Apple platforms, Ctrl+F elsewhere — find within the current
 * conversation (avibe-bot/avibe#4238).
 *
 * Matched on ``code`` so non-QWERTY layouts still resolve physical F, and
 * required EXACT: no Shift (⇧⌘F belongs to global/editor search), no Alt, and
 * only the platform's command modifier. On macOS Ctrl+F is the text system's
 * move-forward-one-character key, so it stays with the focused field (#4680).
 */
export function isFindInChatChord(event: ChordEvent): boolean {
  if (event.altKey || event.shiftKey || event.code !== 'KeyF') return false;
  return isApplePlatform() ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
}

/**
 * Window-level decision for in-chat Find: our chord, not already consumed, not
 * behind a foreground window/dialog, and not while the Show Page iframe is on top.
 */
export function isFindInChatKeydown(
  event: ChordEvent,
  target: Element | null,
  options?: { showPageActive?: boolean },
): boolean {
  return (
    !event.defaultPrevented &&
    !options?.showPageActive &&
    isFindInChatChord(event) &&
    !inForegroundSurface(target)
  );
}

/** Display label for the in-chat Find chord, shown in the desktop ⋯ menu. */
export function findInChatShortcutLabel(): string {
  return isApplePlatform() ? '⌘F' : 'Ctrl+F';
}
