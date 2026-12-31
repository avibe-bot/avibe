import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Bookmark, Check, Copy, GitFork, MessageSquarePlus, SmilePlus, TextQuote, TextSelect } from 'lucide-react';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { Button } from '../ui/button';
import { passageOf, writtenOf, type Passage } from '../../lib/letters';
import { selectedMarkdown, wholeMarkdownRange } from '../../lib/markdownSource';
import { canBeQuoted } from '../../lib/messageQuotes';
import { useAtHand } from '../../lib/atHand';
import { BAR_GAP as GAP, barRoom, barTop } from '../../lib/barRoom';
import { copyTextToClipboard } from '../../lib/utils';
import { leavesFrom } from '../../lib/emojiMotion';
import { Drawing } from './EmojiDrawing';
import { TodoActionIcon, type TodoChatPlace } from './todo/TodoMarks';
import { useTodos, useTodosContext } from './todo/TodosContext';

type SelectionRect = {
  top: number;
  bottom: number;
  left: number;
  right: number;
  width: number;
  height: number;
};

type SelectionState = {
  // What Quote and New session take; empty for an image or a rule alone.
  text: string;
  // The same, as the message it stands in has it.
  /** The same words as they go into the box. */
  quoted: SelectedWords;
  // What Copy writes: the selected Markdown source, or the plain text when the
  // selection reaches no rendered Markdown.
  copyText: string;
  // The selection widened to the whole bubble(s); null outside any bubble.
  whole: Range | null;
  from: string | null;
  // Which of its words, for an emoji on them.
  passage: Passage | null;
  top: number;
  bottom: number;
  left: number;
  first: SelectionRect;
  last: SelectionRect;
  /** The part of the chat in view: what runs beyond it is behind the header or the composer. */
  room: { top: number; bottom: number };
};

const TOOLBAR_H = 36;
const EDGE = 8;
const PRESS_GRACE_MS = 700;
// The toolbar comes when the finger or the mouse button is let go. While it is down, only a selection
// that has stood still this long brings it (owner, 2026-12-29). The same where nobody tells the lift:
// a handle of a standing selection gives the page a touchstart and never an end (iOS 27, measured).
const STANDS_STILL_MS = 1500;
// A change by the keyboard or by the page itself settles this long.
const SETTLE_MS = 150;
// After a finger's lift: iOS writes its last range a few ms later, and the App's own correction beside
// a punctuation mark takes 35 ms more (SelectionEndGuard.js). A double tap selects after its lift.
const LIFT_MS = 60;
const TAP_SELECTS_MS = 500;
// An App may tell the lift of a handle, on the document or the window.
const HANDLE_LIFT_EVENT = 'avibe:native:selection.lift';
// The native click that follows a pointer or keyboard activation already handled.
const CLICK_AFTER_ACTIVATION_MS = 700;
// iOS keeps touch sequences that start within this padding around a selection
// handle in its native selection gesture recognizer. Keep the web toolbar
// outside that region so pointerup/touchend remains deliverable to the button.
const SELECTION_HANDLE_PADDING = 44;
const SELECTION_HANDLE_GAP = SELECTION_HANDLE_PADDING + GAP;

const toSelectionRect = (rect: DOMRect | DOMRectReadOnly): SelectionRect => ({
  top: rect.top,
  bottom: rect.bottom,
  left: rect.left,
  right: rect.right,
  width: rect.width,
  height: rect.height,
});

const selectedRange = (): Range | null => {
  const selection = window.getSelection();
  return selection && !selection.isCollapsed && selection.rangeCount > 0 ? selection.getRangeAt(0) : null;
};
const sameStart = (a: Range, b: Range) => a.startContainer === b.startContainer && a.startOffset === b.startOffset;
const sameEnd = (a: Range, b: Range) => a.endContainer === b.endContainer && a.endOffset === b.endOffset;
const sameRange = (a: Range | null, b: Range | null) => Boolean(a && b && sameStart(a, b) && sameEnd(a, b));

/** The message whose bubble holds all of the selection, and which of its words. */
const messageOf = (range: Range): Pick<SelectionState, 'from' | 'passage'> => {
  const none = { from: null, passage: null };
  const start = range.startContainer;
  const bubble = (start instanceof Element ? start : start.parentElement)?.closest<HTMLElement>('[data-message-bubble], [data-own-bubble]');
  if (!bubble) return none;
  // A triple click ends at the start of what follows, and has none of it: the words decide, not where the range ends.
  const inside = range.cloneRange();
  if (!bubble.contains(range.endContainer)) inside.setEnd(bubble, bubble.childNodes.length);
  if (inside.toString().trim() !== range.toString().trim()) return none;
  const from = bubble.closest<HTMLElement>('[data-message-id]')?.dataset.messageId ?? null;
  return { from, passage: from === null ? null : passageOf(bubble, inside) };
};

/** Selected words of one message: as he sees them, a line for each line and row, and `source` as the message writes them
 *  where that differs. A mention is drawn as a name, and written as whom it names: the message is searched for that.
 *  `nth`: which of the places where they stand there. */
export type SelectedWords = { text: string; source?: string; nth?: number };
const LINES = 'address, blockquote, div, dd, dt, h1, h2, h3, h4, h5, h6, li, p, pre, table, tr';
const NOT_WORDS = 'button, .bot-avatar, .select-none, [aria-hidden="true"], [data-message-marks], [data-message-beside]';

const lines = (text: string) => text.split('\n').map((line) => line.trimEnd()).filter((line) => line.trim()).join('\n').trim();

function selectedWords(range: Range): SelectedWords {
  const words = range.cloneContents();
  const within = range.commonAncestorContainer;
  const code = Boolean((within instanceof Element ? within : within.parentElement)?.closest('pre'));
  for (const other of words.querySelectorAll(NOT_WORDS)) other.remove();
  let text = '';
  const read = (node: Node) => {
    if (node instanceof Text) text += code || node.parentElement?.closest('pre') ? node.data : node.data.replace(/\s+/g, ' ');
    const line = node instanceof Element && (node.matches(LINES) || node.tagName === 'BR');
    if (line) text += '\n';
    else if (node instanceof Element && node.matches('td, th') && node.previousElementSibling) text += ' | ';
    node.childNodes.forEach(read);
    if (line) text += '\n';
  };
  read(words);
  const mentions = words.querySelectorAll<HTMLElement>('[data-bot-mention], [data-agent-mention], [data-session-mention]');
  for (const chip of mentions) chip.replaceWith(writtenOf(chip));
  return {
    text: lines(text),
    ...(mentions.length ? { source: words.textContent!.trim() } : {}),
  };
}

/** The emojis at hand and, as `null`, the way to all of them. Mounted with the toolbar, so their order stays while it is up. */
const Hand: React.FC<{ children: (emoji: string | null) => React.ReactNode }> = ({ children }) => (
  <div className="flex items-center justify-between border-b border-border px-1">{[...useAtHand(), null].map(children)}</div>
);

// A floating toolbar that appears over a text selection inside the chat
// transcript. "Quote" quotes the selection in the current composer
// (only offered when the composer can accept it); "New session" forks +
// prefills the fork's draft (only offered when the session is forkable); "Copy"
// copies the Markdown the selected part of the bubble was written in; "Select
// all" widens the selection to the whole bubble and keeps the toolbar up. It
// follows the selection through scrolling (hides while scrolling, re-shows at the
// new spot) and only disappears when the selection is cleared — so the user can
// scroll to dodge the OS menu.
export const SelectionQuoteToolbar: React.FC<{
  containerRef: React.RefObject<HTMLDivElement | null>;
  // Both write actions are optional and hidden rather than offered just to fail.
  // ``onQuote`` is omitted for a read-only (archived) transcript, whose composer
  // is disabled — inserting there would only leave an unsendable draft.
  // ``from`` is the message the words stand in, when they stand in one.
  onQuote?: (words: SelectedWords, from: string | null) => void;
  /** The emojis at hand above the actions, when the words stand in one message; `null` is the way to all of them. */
  onReact?: (from: string, emoji: string | null, words: Passage | null) => void;
  // Omitted when the session can't be forked (no native id yet, or archived —
  // archive is terminal, so the fork endpoint refuses it).
  onAskInNew?: (text: string) => void;
  /** With a partner it begins a new topic; an ordinary chat is forked into a new session. */
  newTopic?: boolean;
  /** Room metadata for adding chosen words to 待办 / 收藏. */
  todoPlace?: TodoChatPlace | null;
  /** Transcript messages for checking quotability and revision on chosen words. */
  messageById?: ReadonlyMap<string, WorkbenchMessage>;
}> = ({ containerRef, onQuote, onReact, onAskInNew, newTopic = false, todoPlace, messageById }) => {
  const { t } = useTranslation();
  const { todosStatus } = useTodos();
  const { store, canManageTodos, addTodo, strikeTodo, setKeep } = useTodosContext();
  const [sel, setSel] = useState<SelectionState | null>(null);
  const [copied, setCopied] = useState(false);
  // Counts selection changes, so work finishing later (the clipboard write, the
  // dismissal after it) applies only to the selection it was started for.
  const generationRef = useRef(0);
  const toolbarRef = useRef<HTMLDivElement>(null);
  const pressRef = useRef<{
    pointerId: number;
    button: HTMLButtonElement;
    selectionText: string;
    deferred: boolean;
  } | null>(null);
  const pressExpiryRef = useRef<number | null>(null);
  // The range the toolbar stands over: the browser also reports changes that change nothing.
  const drawnRef = useRef<Range | null>(null);
  const activatedAtRef = useRef(Number.NEGATIVE_INFINITY);
  // A receipt for the touch action already run on pointerup, not a selection
  // lock. Only its trailing touchend is consumed; a new gesture clears it.
  const touchActivationRef = useRef<HTMLButtonElement | null>(null);
  // When a touch activation dismisses this portal at pointerup, the browser can
  // still dispatch a trailing synthetic click at the same coordinates onto the
  // bubble underneath (opening MessageActions' bar). Swallow that single click.
  const pendingTouchClickRef = useRef<{ x: number; y: number; at: number } | null>(null);
  const [width, setWidth] = useState(0);
  const [height, setHeight] = useState(TOOLBAR_H);
  // What the phone keeps for its clock: in the App the page runs up under it, and nothing there can be tapped.
  const [clock, setClock] = useState(0);
  // Touch (coarse pointer — phones AND tablets/iPads) is where the OS selection
  // menu coexists; it drives the stagger-positioning.
  const [isTouch] = useState(
    () => typeof window !== 'undefined' && !!window.matchMedia?.('(pointer: coarse)').matches,
  );

  const recompute = useCallback(() => {
    const container = containerRef.current;
    if (!container) return;
    drawnRef.current = null;
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
      setSel(null);
      return;
    }
    const text = selection.toString().trim();
    const range = selection.getRangeAt(0);
    if (!container.contains(range.commonAncestorContainer)) {
      setSel(null);
      return;
    }
    // An image or a rule has no text but still has Markdown to copy.
    const markdown = selectedMarkdown(range, container);
    if (!text && !markdown) {
      setSel(null);
      return;
    }
    const rect = toSelectionRect(range.getBoundingClientRect());
    const lineRects = Array.from(range.getClientRects())
      .filter((lineRect) => lineRect.width || lineRect.height)
      .map(toSelectionRect);
    if (!rect.width && !rect.height && lineRects.length === 0) {
      setSel(null);
      return;
    }
    drawnRef.current = range.cloneRange();
    const room = container.getBoundingClientRect();
    const where = messageOf(range);
    const quoted = where.from ? selectedWords(range) : null;
    setSel({
      text,
      quoted: quoted?.text ? { ...quoted, ...(where.passage ? { nth: where.passage.nth } : {}) } : { text: lines(text.replace(/ *\t */g, ' | ')) },
      copyText: markdown ?? text,
      whole: wholeMarkdownRange(range, container),
      ...where,
      top: rect.top,
      bottom: rect.bottom,
      left: rect.left + rect.width / 2,
      first: lineRects[0] ?? rect,
      last: lineRects[lineRects.length - 1] ?? rect,
      room: { top: room.top, bottom: room.bottom },
    });
  }, [containerRef]);

  const clearPress = useCallback((recomputeDeferred = true) => {
    const deferred = pressRef.current?.deferred ?? false;
    if (pressExpiryRef.current !== null) {
      window.clearTimeout(pressExpiryRef.current);
      pressExpiryRef.current = null;
    }
    pressRef.current = null;
    if (deferred && recomputeDeferred) recompute();
  }, [recompute]);
  const armPressExpiry = useCallback(() => {
    const press = pressRef.current;
    if (!press || pressExpiryRef.current !== null) return;
    pressExpiryRef.current = window.setTimeout(() => {
      if (pressRef.current !== press) return;
      pressRef.current = null;
      pressExpiryRef.current = null;
      recompute();
    }, PRESS_GRACE_MS);
  }, [recompute]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    let timer = 0;
    // What makes the selection now; until something is pressed, what this device is used with.
    let by: 'mouse' | 'finger' | 'keys' = isTouch ? 'finger' : 'mouse';
    // The mouse button or the finger that makes it is down, and its release will be told.
    let held = false;
    // The range that stood when the finger came down: it may be on one of its handles.
    let standing: Range | null = null;
    let liftedAt = Number.NEGATIVE_INFINITY;
    const showIn = (ms: number) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = 0;
        recompute();
      }, ms);
    };
    const hold = (on: 'mouse' | 'finger', told: boolean) => {
      by = on;
      held = told;
      liftedAt = Number.NEGATIVE_INFINITY;
      if (timer) showIn(STANDS_STILL_MS);
    };
    const letGo = (ms: number) => {
      if (!held) return;
      held = false;
      showIn(ms);
    };
    const inToolbar = (e: Event) => Boolean(toolbarRef.current?.contains(e.target as Node));
    const onPointerDown = (e: PointerEvent) => {
      if (!inToolbar(e) && e.pointerType === 'mouse') {
        standing = null;
        // A Mac's ctrl-click opens the menu, and its release is never told.
        hold('mouse', e.button === 0 && !e.ctrlKey);
      }
      // A new gesture invalidates any prior button press, including one whose
      // terminal event was delivered outside the toolbar or not delivered at all.
      touchActivationRef.current = null;
      pendingTouchClickRef.current = null;
      clearPress();
    };
    const onDocumentClick = (e: MouseEvent) => {
      const pending = pendingTouchClickRef.current;
      if (!pending) return;
      pendingTouchClickRef.current = null;
      // Never swallow keyboard/AT clicks (detail === 0) or clicks elsewhere on the page.
      if (e.detail === 0) return;
      if (e.timeStamp - pending.at > CLICK_AFTER_ACTIVATION_MS) return;
      if (Math.hypot(e.clientX - pending.x, e.clientY - pending.y) > 24) return;
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
    };
    // A second click may be followed by a third, which selects more.
    const onMouseUp = (e: MouseEvent) => {
      if (by === 'mouse') letGo(e.detail > 1 ? SETTLE_MS : 0);
    };
    // A release nobody reported (over the system's menu, after a native drag) shows in the next move.
    const onPointerMove = (e: PointerEvent) => {
      if (by === 'mouse' && e.pointerType === 'mouse' && !(e.buttons & 1)) letGo(0);
    };
    const onMouseTaken = () => {
      if (by === 'mouse') letGo(0);
    };
    const onTouchStart = (e: TouchEvent) => {
      if (inToolbar(e) || e.touches.length > 1) return;
      standing = selectedRange()?.cloneRange() ?? null;
      hold('finger', !standing);
    };
    // After a handle the end comes late, with the next finger, whose start follows at once.
    const onTouchEnd = (e: TouchEvent) => {
      if (by !== 'finger' || e.touches.length > 0) return;
      standing = null;
      liftedAt = performance.now();
      if (held) letGo(LIFT_MS);
      else if (timer) showIn(SETTLE_MS);
    };
    const onTouchCancel = () => {
      if (by === 'finger') letGo(STANDS_STILL_MS);
    };
    const onHandleLift = () => {
      held = false;
      standing = null;
      liftedAt = performance.now();
      showIn(LIFT_MS);
    };
    const onKeyDown = () => {
      if (by === 'mouse' && held) return;
      by = 'keys';
      held = false;
    };
    const onSelectionChange = () => {
      generationRef.current += 1;
      setCopied(false);
      const press = pressRef.current;
      const currentText = window.getSelection()?.toString().trim() ?? '';
      if (press && (!currentText || currentText === press.selectionText)) {
        // Keep the rendered snapshot alive for a short time so a browser
        // selectionchange between pointerdown and pointerup cannot cancel a
        // valid tap. The expiry still releases missing terminal events.
        window.clearTimeout(timer);
        timer = 0;
        press.deferred = true;
        armPressExpiry();
        return;
      }
      clearPress();
      const range = selectedRange();
      if (by === 'keys' || sameRange(range, drawnRef.current)) {
        showIn(SETTLE_MS);
        return;
      }
      // Drawn already, so this is no last write of the lift before it.
      if (drawnRef.current) liftedAt = Number.NEGATIVE_INFINITY;
      drawnRef.current = null;
      setSel(null);
      // A press on other words, not on a handle, moves both ends; its lift is told.
      if (standing && (!range || !(sameStart(range, standing) || sameEnd(range, standing)))) {
        standing = null;
        held = true;
      }
      if (held || standing) showIn(STANDS_STILL_MS);
      else if (by === 'mouse') showIn(SETTLE_MS);
      else showIn(performance.now() - liftedAt < TAP_SELECTS_MS ? LIFT_MS : STANDS_STILL_MS);
    };
    // Follow the selection through scrolling: hide while scrolling, then re-show
    // at the new position once it settles. The toolbar persists as long as the
    // selection exists, so the user can scroll to move it clear of the OS menu.
    const onScroll = () => {
      clearPress();
      setSel(null);
      showIn(held ? STANDS_STILL_MS : SETTLE_MS);
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('click', onDocumentClick, true);
    document.addEventListener('selectionchange', onSelectionChange);
    document.addEventListener('mouseup', onMouseUp, true);
    document.addEventListener('pointermove', onPointerMove, { capture: true, passive: true });
    document.addEventListener('pointercancel', onMouseTaken, true);
    document.addEventListener('dragend', onMouseTaken, true);
    window.addEventListener('blur', onMouseTaken);
    document.addEventListener('touchstart', onTouchStart, { capture: true, passive: true });
    document.addEventListener('touchend', onTouchEnd, true);
    document.addEventListener('touchcancel', onTouchCancel, true);
    document.addEventListener('keydown', onKeyDown, true);
    window.addEventListener(HANDLE_LIFT_EVENT, onHandleLift, true);
    container.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      window.clearTimeout(timer);
      clearPress(false);
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.removeEventListener('click', onDocumentClick, true);
      document.removeEventListener('selectionchange', onSelectionChange);
      document.removeEventListener('mouseup', onMouseUp, true);
      document.removeEventListener('pointermove', onPointerMove, true);
      document.removeEventListener('pointercancel', onMouseTaken, true);
      document.removeEventListener('dragend', onMouseTaken, true);
      window.removeEventListener('blur', onMouseTaken);
      document.removeEventListener('touchstart', onTouchStart, true);
      document.removeEventListener('touchend', onTouchEnd, true);
      document.removeEventListener('touchcancel', onTouchCancel, true);
      document.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener(HANDLE_LIFT_EVENT, onHandleLift, true);
      container.removeEventListener('scroll', onScroll);
    };
  }, [armPressExpiry, clearPress, containerRef, isTouch, recompute]);

  const canTodo = Boolean(canManageTodos && todosStatus !== 'forbidden' && todoPlace && !todoPlace.readOnly);

  // Measure the rendered toolbar so we can clamp it on-screen by its real width
  // and height (label widths vary by locale + which actions are shown).
  useLayoutEffect(() => {
    if (sel && toolbarRef.current) {
      setWidth(toolbarRef.current.offsetWidth);
      setHeight(toolbarRef.current.offsetHeight || TOOLBAR_H);
      setClock(Number.parseFloat(getComputedStyle(toolbarRef.current).scrollMarginTop) || 0);
    }
  }, [sel, onQuote, onReact, onAskInNew, isTouch, todoPlace, canTodo]);

  if (!sel) return null;
  // Quote and New session carry text, so an image or a rule alone offers neither.
  const quote = sel.text ? onQuote : undefined;
  const ask = sel.text ? onAskInNew : undefined;

  const dismiss = () => {
    clearPress(false);
    window.getSelection()?.removeAllRanges();
    setSel(null);
    setCopied(false);
  };
  const runQuote = () => {
    onQuote?.(sel.quoted, sel.from);
    dismiss();
  };
  const runAsk = () => {
    onAskInNew?.(sel.text);
    dismiss();
  };
  const runCopy = () => {
    const generation = generationRef.current;
    void copyTextToClipboard(sel.copyText).then((ok) => {
      if (!ok || generationRef.current !== generation) return;
      setCopied(true);
      window.setTimeout(() => {
        if (generationRef.current === generation) dismiss();
      }, 800);
    });
  };
  // Nothing dismisses, since the bubble is still selected: the toolbar is
  // re-read over the widened selection at once, so Copy right after copies it.
  const runSelectAll = () => {
    const selection = window.getSelection();
    if (!sel.whole || !selection) return;
    selection.removeAllRanges();
    selection.addRange(sel.whole.cloneRange());
    recompute();
  };

  // Activate on pointerup (mouse + touch), Enter/Space (keyboard), or a click no
  // pointer or key activation preceded (assistive technology). The
  // pointerdown preventDefault keeps the text selection alive. We deliberately
  // keep only a short-lived gesture match here: iOS can deliver pointerdown
  // for a touch near a selection handle without ever delivering pointerup, so
  // state that waits for an end event must not gate selection recomputation.
  const handlePointerDown = (e: React.PointerEvent<HTMLButtonElement>) => {
    clearPress();
    if (!e.isPrimary || e.button !== 0) return;
    e.preventDefault();
    pressRef.current = {
      pointerId: e.pointerId,
      button: e.currentTarget,
      selectionText: sel.text,
      deferred: false,
    };
  };
  const handlePointerUp = (e: React.PointerEvent<HTMLButtonElement>, run: () => void) => {
    const press = pressRef.current;
    const mismatch = (
      !press
      || !e.isPrimary
      || e.button !== 0
      || press.pointerId !== e.pointerId
      || press.button !== e.currentTarget
    );
    const rect = e.currentTarget.getBoundingClientRect();
    const releasedInside = (
      !mismatch
      && e.clientX >= rect.left
      && e.clientX <= rect.right
      && e.clientY >= rect.top
      && e.clientY <= rect.bottom
    );
    clearPress(!releasedInside);
    if (!releasedInside) {
      return;
    }
    activatedAtRef.current = e.timeStamp;
    touchActivationRef.current = e.pointerType === 'touch' ? e.currentTarget : null;
    pendingTouchClickRef.current = e.pointerType === 'touch'
      ? { x: e.clientX, y: e.clientY, at: e.timeStamp }
      : null;
    run();
  };
  const handleTouchEnd = (e: React.TouchEvent) => {
    // iOS's native tap processing follows pointerup and can clear the range we
    // just widened. Cancelling pointerdown only suppresses compatibility mouse
    // events; consume this touch default too, but only for a completed action.
    if (touchActivationRef.current?.contains(e.target as Node)) {
      e.preventDefault();
      pendingTouchClickRef.current = null;
    }
    touchActivationRef.current = null;
  };
  const handleKeyDown = (e: React.KeyboardEvent, run: () => void) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      activatedAtRef.current = e.timeStamp;
      run();
    }
  };
  // Assistive technology (VoiceOver, TalkBack, switch access) activates a button
  // with a click alone; a pointer or key activation is followed by one as well.
  const handleClick = (e: React.MouseEvent, run: () => void) => {
    if (e.timeStamp - activatedAtRef.current < CLICK_AFTER_ACTIVATION_MS) return;
    run();
  };

  const toolbarHeight = height || TOOLBAR_H;
  const placementGap = isTouch ? SELECTION_HANDLE_GAP : GAP;
  const room = barRoom(sel.room, toolbarHeight, clock);
  const { highest, lowest } = room;
  const preferBelow = (sel.top + sel.bottom) / 2 >= window.innerHeight / 2;
  // Anchor above/below the vertical extent of BOTH endpoint lines. On a single
  // line, the first and last rects can differ by a fraction of a pixel (bold vs
  // regular text); anchoring on one alone left each slot overlapping the other
  // endpoint's handle region, dropping the toolbar to the viewport edge.
  const anchorTop = Math.min(sel.first.top, sel.last.top);
  const anchorBottom = Math.max(sel.first.bottom, sel.last.bottom);
  const clampTop = (rawTop: number) => Math.min(Math.max(rawTop, highest), lowest);
  const preferredAboveTop = clampTop(anchorTop - toolbarHeight - placementGap);
  const preferredBelowTop = clampTop(anchorBottom + placementGap);
  // Clamp by the on-screen (capped) width so a toolbar wider than the viewport
  // centers + scrolls internally instead of pushing an edge off-screen.
  const leftHalf = Math.min(width, window.innerWidth - 2 * EDGE) / 2;
  const left = Math.min(
    Math.max(sel.left, EDGE + leftHalf),
    window.innerWidth - EDGE - leftHalf,
  );

  let top: number;
  if (!isTouch) {
    // Desktop has no OS selection menu: above, or below, or the end of the chat away from the words in view.
    const middle = (Math.max(anchorTop, sel.room.top) + Math.min(anchorBottom, sel.room.bottom)) / 2;
    top = barTop(room, toolbarHeight, [anchorTop - toolbarHeight - GAP, anchorBottom + GAP], middle);
  } else {
    // A toolbar is safe only when its full rectangle misses both endpoint
    // handle regions. This matters for long selections: neither the area above
    // the first line nor the area below the last line may fit, while the
    // middle band between those two regions still can.
    const measuredWidth = width || Math.max(0, window.innerWidth - 2 * EDGE);
    const measuredHalf = Math.min(measuredWidth, window.innerWidth - 2 * EDGE) / 2;
    const toolbarLeft = left - measuredHalf;
    const toolbarRight = left + measuredHalf;
    const safeRects = [sel.first, sel.last].map((rect) => ({
      top: rect.top - SELECTION_HANDLE_GAP,
      bottom: rect.bottom + SELECTION_HANDLE_GAP,
      left: rect.left - SELECTION_HANDLE_GAP,
      right: rect.right + SELECTION_HANDLE_GAP,
    }));
    const clearBy = (reach: number) => (candidateTop: number) => ![sel.first, sel.last].some((rect) => (
      toolbarLeft < rect.right + reach
      && toolbarRight > rect.left - reach
      && candidateTop < rect.bottom + reach
      && candidateTop + toolbarHeight > rect.top - reach
    ));
    const overlapArea = (candidateTop: number) => safeRects.reduce((total, rect) => {
      const overlapWidth = Math.max(0, Math.min(toolbarRight, rect.right) - Math.max(toolbarLeft, rect.left));
      const overlapHeight = Math.max(
        0,
        Math.min(candidateTop + toolbarHeight, rect.bottom) - Math.max(candidateTop, rect.top),
      );
      return total + overlapWidth * overlapHeight;
    }, 0);
    const middleStart = sel.first.bottom + SELECTION_HANDLE_GAP;
    const middleEnd = sel.last.top - SELECTION_HANDLE_GAP - toolbarHeight;
    const middleTop = middleStart <= middleEnd
      ? clampTop((middleStart + middleEnd) / 2)
      : null;
    const candidates = [
      preferBelow ? preferredBelowTop : preferredAboveTop,
      preferBelow ? preferredAboveTop : preferredBelowTop,
      ...(middleTop === null ? [] : [middleTop]),
      highest,
      lowest,
    ];
    const safeCandidate = candidates.find(clearBy(SELECTION_HANDLE_GAP)) ?? candidates.find(clearBy(SELECTION_HANDLE_PADDING));
    // A finger does not reach a button beside a handle. Only where the chat has no other place left (the keyboard is
    // open, the words fill what is seen) the toolbar may lie over the header or the composer.
    const screen = barRoom({ top: 0, bottom: Infinity }, toolbarHeight, clock);
    const outside = [
      ...(anchorTop >= sel.room.top ? [screen.highest] : []),
      ...(anchorBottom <= sel.room.bottom ? [screen.lowest] : []),
    ];
    top = safeCandidate ?? [...candidates, ...outside].reduce((best, candidateTop) => (
      overlapArea(candidateTop) < overlapArea(best) ? candidateTop : best
    ));
  }

  const from = onReact ? sel.from : null;
  const reactWith = (emoji: string | null, { currentTarget }: React.SyntheticEvent) => () => {
    if (emoji) leavesFrom(currentTarget, emoji);
    if (from) onReact?.(from, emoji, sel.passage);
    dismiss();
  };
  const selectedMessage = sel.from && messageById ? messageById.get(sel.from) : undefined;
  const messageEligible = !messageById || canBeQuoted(selectedMessage);
  const canKeepSelection = Boolean(sel.text && sel.from && sel.passage && todoPlace && messageEligible);
  const wordsText = sel.text.replace(/\s+/g, ' ').trim();
  const keptAlready = canKeepSelection && sel.from ? store.keepOfWords(sel.from, sel.passage) : undefined;
  const todoAlready = canKeepSelection && canTodo && sel.from ? store.todoOfWords(sel.from, sel.passage) : undefined;
  const runTodo = () => {
    if (todoAlready) {
      strikeTodo(todoAlready);
    } else if (canKeepSelection && canTodo && sel.from && sel.passage && todoPlace) {
      addTodo({
        sessionId: todoPlace.sessionId,
        messageId: sel.from,
        partner: todoPlace.partner,
        topic: todoPlace.topic,
        title: todoPlace.title,
        agentBackend: todoPlace.agentBackend,
        line: wordsText,
        words: sel.passage,
      });
    }
    dismiss();
  };
  const runKeep = () => {
    if (canKeepSelection && sel.from && sel.passage && todoPlace) {
      setKeep({
        sessionId: todoPlace.sessionId,
        messageId: sel.from,
        kept: !keptAlready,
        words: sel.passage,
        optimistic: {
          partner: todoPlace.partner,
          topic: todoPlace.topic,
          title: todoPlace.title,
          agent_backend: todoPlace.agentBackend ?? null,
          line: wordsText,
          at: new Date().toISOString(),
        },
      });
    }
    dismiss();
  };
  // Closer together on the narrowest phones, where four actions with English words would not all fit.
  const itemClass = 'h-9 gap-1.5 rounded-none px-3 text-[13px] font-medium max-[400px]:gap-1 max-[400px]:px-2';

  return createPortal(
    <div
      ref={toolbarRef}
      role="toolbar"
      onTouchEnd={handleTouchEnd}
      style={{ position: 'fixed', top, left, maxWidth: 'calc(100vw - 16px)', transform: 'translateX(-50%)', zIndex: 60 }}
      // The scroll margin only tells the safe area to the measurement above.
      className="flex scroll-mt-[env(safe-area-inset-top)] flex-col overflow-hidden rounded-lg border border-edge bg-popover shadow-elevation-2"
    >
      {from && (
        <Hand>
          {(emoji) => (
            <Button
              key={emoji ?? 'more'}
              variant="ghost"
              aria-label={emoji ?? t('chat.react.more')}
              className="grid size-10 place-items-center rounded-full p-0 text-xl leading-none text-muted"
              onPointerDown={handlePointerDown}
              onPointerUp={(e) => handlePointerUp(e, reactWith(emoji, e))}
              onKeyDown={(e) => handleKeyDown(e, reactWith(emoji, e))}
              onClick={(e) => handleClick(e, reactWith(emoji, e))}
            >
              {emoji ? <Drawing emoji={emoji} size={22} /> : <SmilePlus className="size-4" />}
            </Button>
          )}
        </Hand>
      )}
      <div data-selection-items="" className="flex items-center overflow-x-auto">
      {/* Separators sit BEFORE each item after the first, so a hidden action
          never leaves a dangling divider at the edge of the bar. */}
      {quote && (
        <Button
          variant="ghost"
          className={itemClass}
          onPointerDown={handlePointerDown}
          onPointerUp={(e) => handlePointerUp(e, runQuote)}
          onKeyDown={(e) => handleKeyDown(e, runQuote)}
          onClick={(e) => handleClick(e, runQuote)}
        >
          <TextQuote className="size-3.5 text-muted" />
          {t('chat.selection.quote')}
        </Button>
      )}
      {ask && (
        <>
          {quote && <span className="h-5 w-px shrink-0 bg-border" />}
          <Button
            variant="ghost"
            className={itemClass}
            onPointerDown={handlePointerDown}
            onPointerUp={(e) => handlePointerUp(e, runAsk)}
            onKeyDown={(e) => handleKeyDown(e, runAsk)}
            onClick={(e) => handleClick(e, runAsk)}
          >
            {newTopic ? <MessageSquarePlus className="size-3.5 text-muted" /> : <GitFork className="size-3.5 text-muted" />}
            {t(newTopic ? 'chat.selection.askInNewTopic' : 'chat.selection.askInNew')}
          </Button>
        </>
      )}
      {(quote || ask) && <span className="h-5 w-px shrink-0 bg-border" />}
      <Button
        variant="ghost"
        className={itemClass}
        onPointerDown={handlePointerDown}
        onPointerUp={(e) => handlePointerUp(e, runCopy)}
        onKeyDown={(e) => handleKeyDown(e, runCopy)}
        onClick={(e) => handleClick(e, runCopy)}
      >
        {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5 text-muted" />}
        {t('chat.selection.copy')}
      </Button>
      {sel.whole && (
        <>
          <span className="h-5 w-px shrink-0 bg-border" />
          <Button
            variant="ghost"
            className={itemClass}
            onPointerDown={handlePointerDown}
            onPointerUp={(e) => handlePointerUp(e, runSelectAll)}
            onKeyDown={(e) => handleKeyDown(e, runSelectAll)}
            onClick={(e) => handleClick(e, runSelectAll)}
          >
            <TextSelect className="size-3.5 text-muted" />
            {t('chat.selection.selectAll')}
          </Button>
        </>
      )}
      </div>
      {/* Second row for 待办 / 收藏 so today's selection row never moves and each is one tap away. */}
      {canKeepSelection && (
        <div data-selection-keep="" className="flex items-center border-t border-border">
          {canTodo ? (
            <>
              <Button
                variant="ghost"
                data-selection-todo=""
                className={itemClass}
                onPointerDown={handlePointerDown}
                onPointerUp={(e) => handlePointerUp(e, runTodo)}
                onKeyDown={(e) => handleKeyDown(e, runTodo)}
                onClick={(e) => handleClick(e, runTodo)}
              >
                <TodoActionIcon crossed={Boolean(todoAlready)} />
                {todoAlready ? t('todo.cross') : t('todo.add')}
              </Button>
              <span className="h-5 w-px shrink-0 bg-border" />
            </>
          ) : null}
          <Button
            variant="ghost"
            data-selection-kept=""
            className={itemClass}
            onPointerDown={handlePointerDown}
            onPointerUp={(e) => handlePointerUp(e, runKeep)}
            onKeyDown={(e) => handleKeyDown(e, runKeep)}
            onClick={(e) => handleClick(e, runKeep)}
          >
            <Bookmark className={keptAlready ? 'size-3.5 fill-current text-mint-ink' : 'size-3.5 text-muted'} />
            {keptAlready ? t('todo.unkeep') : t('todo.keep')}
          </Button>
        </div>
      )}
    </div>,
    document.body,
  );
};
