import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { MutableRefObject } from 'react';
import { flushSync } from 'react-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { chatRowKind, isAgentAuthored } from '../../lib/chatRowKind';
import { hasActiveTranscriptMotion } from '../../lib/transcriptMotion';

/**
 * Only engage far-off-screen body offloading on genuinely long transcripts.
 * Short and medium conversations keep every row mounted with zero observer overhead.
 */
export const OFFLOAD_MIN_MESSAGES = 60;

/**
 * Always keep the newest tail rows mounted so active replies, thinking/working
 * handoffs, and bottom-pinned views never offload or re-mount near the bottom.
 */
export const TAIL_KEEP_MOUNTED_COUNT = 20;

const OVERSCAN_VIEWPORT_MULTIPLIER = 1.5;
const MIN_OVERSCAN_PX = 800;
const WIDTH_INVALIDATION_THRESHOLD_PX = 2;
const MOTION_RETRY_DELAY_MS = 250;

const EMPTY_HEIGHT_MAP: ReadonlyMap<string, number> = new Map();

type MeasuredRowEntry = {
  height: number;
  message: WorkbenchMessage;
};

/**
 * Pure eligibility predicate: whether a transcript row's inner body may be
 * offloaded when it is far outside the viewport and its exact height is locked.
 *
 * Interactive cards (annotations, notifications/health/failure actions, harness
 * disclosures, vault provision requests, agent-authored `$<SECRET>` requests,
 * and unanswered quick replies) always stay mounted so their live state and
 * controls are never disturbed.
 */
export function isMessageRowOffloadEligible(
  message: WorkbenchMessage,
  options: {
    hasVaultRequests?: boolean;
  } = {},
): boolean {
  if (options.hasVaultRequests) return false;
  const row = chatRowKind(message);
  if (row.kind === 'annotation' || row.kind === 'notify' || row.kind === 'harness' || row.kind === 'goesOn') {
    return false;
  }
  // What stands under it has buttons that come and go.
  if (message.unsent || message.delivery_pending) return false;
  const agentAuthored = isAgentAuthored(message);
  if (agentAuthored) {
    if (message.text && message.text.includes('$<')) return false;
    const content = message.content as { quick_replies?: unknown; quick_reply_chosen?: unknown } | null;
    if (
      Array.isArray(content?.quick_replies) &&
      content.quick_replies.some((x) => typeof x === 'string' && x.length > 0) &&
      typeof content.quick_reply_chosen !== 'string'
    ) {
      return false;
    }
  }
  return true;
}

function isRowAnimating(el: HTMLElement): boolean {
  return typeof el.getAnimations === 'function'
    && el.getAnimations().some((animation) => animation.playState === 'running');
}

function hasIncompleteImages(el: HTMLElement): boolean {
  const images = el.getElementsByTagName('img');
  for (let i = 0; i < images.length; i += 1) {
    if (!images[i].complete) return true;
  }
  return false;
}

function hasActiveMediaElement(el: HTMLElement): boolean {
  for (const tag of ['audio', 'video'] as const) {
    const nodes = el.getElementsByTagName(tag);
    for (let i = 0; i < nodes.length; i += 1) {
      const media = nodes[i];
      if (!media.paused || (media.currentTime > 0 && !media.ended)) return true;
    }
  }
  return false;
}

function hasCodeWrapOverride(el: HTMLElement): boolean {
  return el.querySelector('[data-wrap-override]') !== null;
}

function isPlaceholderRendered(el: HTMLElement): boolean {
  return Boolean(el.firstElementChild?.hasAttribute('data-offloaded-body'));
}

function hasSelectionInContainer(container: HTMLElement): boolean {
  if (typeof window === 'undefined' || typeof window.getSelection !== 'function') return false;
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) return false;
  const { anchorNode, focusNode } = selection;
  if (anchorNode && container.contains(anchorNode)) return true;
  if (focusNode && container.contains(focusNode)) return true;
  if (typeof selection.containsNode === 'function') {
    try {
      return selection.containsNode(container, true);
    } catch {
      return false;
    }
  }
  return false;
}

function sameHeightMap(a: ReadonlyMap<string, number>, b: ReadonlyMap<string, number>): boolean {
  if (a.size !== b.size) return false;
  for (const [key, value] of a) {
    if (b.get(key) !== value) return false;
  }
  return true;
}

export interface UseTranscriptRowOffloadOptions {
  sessionId: string;
  messages: readonly WorkbenchMessage[];
  messageById: ReadonlyMap<string, WorkbenchMessage>;
  messageFontSize: number;
  /** Secondary layout-affecting key (e.g. UI language + instanceKind) whose change invalidates cached heights. */
  layoutVariantKey?: string;
  scrollRef: MutableRefObject<HTMLDivElement | null>;
  contentRef: MutableRefObject<HTMLDivElement | null>;
  disabled?: boolean;
  /** Message ids that must stay mounted right now (tail, pending, find matches, jumps, unread divider, etc.). */
  pinnedIds: ReadonlySet<string>;
  /** Message ids whose row kind/cards are structurally ineligible for offloading. */
  ineligibleIds: ReadonlySet<string>;
}

/**
 * Offloads inner bodies of settled, far-off-screen transcript rows on long chats
 * (`messages.length > OFFLOAD_MIN_MESSAGES`) while keeping every `[data-message-id]`
 * wrapper mounted at its exact previously measured height.
 *
 * Guarantees:
 * - Never uses `contain: layout` or `content-visibility: auto` (WebKit stacking safety).
 * - Never guesses heights: a row is offloaded ONLY after its exact rendered height
 *   (`> 0`) has been measured for the current `(sessionId, contentWidth, fontSize, message)`.
 * - Gracefully degrades to full rendering when `IntersectionObserver` is unavailable,
 *   during printing (`beforeprint`), or when the scroll container has no laid-out height.
 * - Immediately restores rows synchronously on render when they enter `pinnedIds`
 *   (e.g., `ChatFind` matches, deep links, unread jumps) or when IO reports them within
 *   the ±1.5-viewport overscan band.
 */
export function useTranscriptRowOffload({
  sessionId,
  messages,
  messageById,
  messageFontSize,
  layoutVariantKey = '',
  scrollRef,
  contentRef,
  disabled = false,
  pinnedIds,
  ineligibleIds,
}: UseTranscriptRowOffloadOptions): ReadonlyMap<string, number> {
  const [printing, setPrinting] = useState(false);

  const active =
    !disabled &&
    !printing &&
    messages.length > OFFLOAD_MIN_MESSAGES &&
    typeof IntersectionObserver !== 'undefined';

  // Increment an activation epoch whenever offloading transitions true -> false
  // (e.g. Jump to latest dropping messages.length <= 60, skeleton toggle, print)
  // so re-entering active=true can never synchronously reuse stale pre-resize heights.
  const [activationEpoch, setActivationEpoch] = useState(0);
  const [prevActive, setPrevActive] = useState(active);
  if (prevActive !== active) {
    setPrevActive(active);
    if (!active) {
      setActivationEpoch((n) => n + 1);
    }
  }

  const scopeKey = `${sessionId}:${messageFontSize}:${layoutVariantKey}:${activationEpoch}`;

  const [offloadedState, setOffloadedState] = useState<{
    scopeKey: string;
    heights: ReadonlyMap<string, number>;
  }>(() => ({
    scopeKey,
    heights: EMPTY_HEIGHT_MAP,
  }));

  const measuredRef = useRef<{
    scopeKey: string;
    width: number;
    byId: Map<string, MeasuredRowEntry>;
  }>({
    scopeKey,
    width: 0,
    byId: new Map(),
  });

  const nearViewportIdsRef = useRef<Set<string>>(new Set());
  const observedElsRef = useRef<Map<string, HTMLElement>>(new Map());
  const currentHeightsRef = useRef<ReadonlyMap<string, number>>(EMPTY_HEIGHT_MAP);
  const deferredRetryTimerRef = useRef<number | null>(null);
  const postCommitRemeasureRafRef = useRef<number>(0);
  const needsSelectionRetryRef = useRef(false);
  const reconcileRef = useRef<(() => void) | null>(null);
  const ioControllerRef = useRef<{
    observer: IntersectionObserver | null;
    bucket: number;
    scopeKey: string;
  }>({
    observer: null,
    bucket: 0,
    scopeKey,
  });

  const pinnedIdsRef = useRef(pinnedIds);
  const ineligibleIdsRef = useRef(ineligibleIds);
  const messageByIdRef = useRef(messageById);

  // Synchronously expose empty map when deactivated or on session/font-size/locale/
  // activation-epoch change before effects run — no cascading setState inside effects.
  const activeHeights =
    active && offloadedState.scopeKey === scopeKey
      ? offloadedState.heights
      : EMPTY_HEIGHT_MAP;

  useLayoutEffect(() => {
    pinnedIdsRef.current = pinnedIds;
    ineligibleIdsRef.current = ineligibleIds;
    messageByIdRef.current = messageById;
    currentHeightsRef.current = activeHeights;
  }, [pinnedIds, ineligibleIds, messageById, activeHeights]);

  // Disable offloading during browser print and flush synchronously so every row
  // body is committed to the DOM before `beforeprint` returns and the browser
  // captures print layout.
  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const onBeforePrint = () => {
      flushSync(() => {
        setPrinting(true);
        setOffloadedState((prev) => (prev.heights.size === 0 ? prev : { ...prev, heights: EMPTY_HEIGHT_MAP }));
      });
    };
    const onAfterPrint = () => setPrinting(false);
    window.addEventListener('beforeprint', onBeforePrint);
    window.addEventListener('afterprint', onAfterPrint);
    return () => {
      window.removeEventListener('beforeprint', onBeforePrint);
      window.removeEventListener('afterprint', onAfterPrint);
    };
  }, []);

  const commitHeights = useCallback(
    (next: ReadonlyMap<string, number>) => {
      setOffloadedState((prev) => {
        if (prev.scopeKey === scopeKey && sameHeightMap(prev.heights, next)) {
          return prev;
        }
        return { scopeKey, heights: next };
      });
    },
    [scopeKey],
  );

  const schedulePostCommitRemeasure = useCallback(() => {
    if (postCommitRemeasureRafRef.current || typeof requestAnimationFrame !== 'function') return;
    postCommitRemeasureRafRef.current = requestAnimationFrame(() => {
      postCommitRemeasureRafRef.current = 0;
      reconcileRef.current?.();
    });
  }, []);

  const reconcileOffloadedFromKnownState = useCallback(
    (entryHeights?: ReadonlyMap<string, number>) => {
      const content = contentRef.current;
      const scroller = scrollRef.current;
      if (!content || !scroller) return;
      const viewportHeight = scroller.clientHeight;
      if (viewportHeight <= 0) {
        if (currentHeightsRef.current.size > 0) commitHeights(EMPTY_HEIGHT_MAP);
        return;
      }

      const contentWidth = content.clientWidth;
      if (
        measuredRef.current.width > 0 &&
        contentWidth > 0 &&
        Math.abs(contentWidth - measuredRef.current.width) >= WIDTH_INVALIDATION_THRESHOLD_PX
      ) {
        measuredRef.current.width = contentWidth;
        measuredRef.current.byId.clear();
        commitHeights(EMPTY_HEIGHT_MAP);
        schedulePostCommitRemeasure();
        return;
      }
      if (contentWidth > 0 && measuredRef.current.width === 0) {
        measuredRef.current.width = contentWidth;
      }

      const motionActive = hasActiveTranscriptMotion(content);
      const selectionActive = hasSelectionInContainer(content);
      const canAddNewOffloads = !motionActive && !selectionActive;
      let deferredAny = false;
      let needsRemeasureAfterCommit = false;

      const pinned = pinnedIdsRef.current;
      const ineligible = ineligibleIdsRef.current;
      const byId = messageByIdRef.current;
      const near = nearViewportIdsRef.current;
      const prev = currentHeightsRef.current;
      const next = new Map<string, number>();

      for (const [id, el] of observedElsRef.current) {
        if (!el.isConnected) continue;
        const message = byId.get(id);
        if (!message) continue;

        // Near viewport, pinned, or structurally ineligible -> always mounted in full.
        // Drop any cached measurement so interactive height changes while mounted
        // (such as toggling CodeBlock "Wrap Lines") are freshly measured next time.
        if (near.has(id) || pinned.has(id) || ineligible.has(id)) {
          measuredRef.current.byId.delete(id);
          continue;
        }

        const cached = measuredRef.current.byId.get(id);
        const alreadyOffloaded = prev.has(id);

        if (alreadyOffloaded && cached && cached.message === message && cached.height > 0) {
          next.set(id, cached.height);
          continue;
        }

        // Never measure an offloaded placeholder as a real height (e.g. when a
        // message reference updated while offloaded, or right after width
        // invalidation before React has committed the restored body). Omit the
        // row so React mounts the real body first, then re-measure on the next frame.
        if (isPlaceholderRendered(el)) {
          measuredRef.current.byId.delete(id);
          needsRemeasureAfterCommit = true;
          continue;
        }

        if (!canAddNewOffloads) {
          deferredAny = true;
          continue;
        }

        if (hasCodeWrapOverride(el)) {
          measuredRef.current.byId.delete(id);
          continue;
        }

        if (isRowAnimating(el) || hasIncompleteImages(el) || hasActiveMediaElement(el)) {
          deferredAny = true;
          continue;
        }

        // A mounted body is transitioning to offloaded: always take a fresh
        // measurement (preferring the free IO bounding rect, falling back to
        // getBoundingClientRect) so any interactive layout change while mounted
        // (e.g. CodeBlock Wrap Lines toggle) is captured with zero scroll shift.
        const ioHeight = entryHeights?.get(id) ?? 0;
        const height = ioHeight > 0 ? ioHeight : el.getBoundingClientRect().height;
        if (Number.isFinite(height) && height > 0) {
          measuredRef.current.byId.set(id, { height, message });
          next.set(id, height);
        }
      }

      if (deferredAny) {
        if (selectionActive) {
          needsSelectionRetryRef.current = true;
        }
        if (motionActive && deferredRetryTimerRef.current === null && typeof window !== 'undefined') {
          deferredRetryTimerRef.current = window.setTimeout(() => {
            deferredRetryTimerRef.current = null;
            reconcileRef.current?.();
          }, MOTION_RETRY_DELAY_MS);
        }
      }

      commitHeights(next);

      if (needsRemeasureAfterCommit) {
        schedulePostCommitRemeasure();
      }
    },
    [commitHeights, contentRef, schedulePostCommitRemeasure, scrollRef],
  );

  useLayoutEffect(() => {
    reconcileRef.current = () => reconcileOffloadedFromKnownState();
  }, [reconcileOffloadedFromKnownState]);

  // When a selection clears after deferring offloads, run one catch-up pass.
  useEffect(() => {
    if (!active || typeof document === 'undefined') return undefined;
    const onSelectionChange = () => {
      if (!needsSelectionRetryRef.current) return;
      const content = contentRef.current;
      if (!content || hasSelectionInContainer(content)) return;
      needsSelectionRetryRef.current = false;
      reconcileOffloadedFromKnownState();
    };
    document.addEventListener('selectionchange', onSelectionChange);
    return () => document.removeEventListener('selectionchange', onSelectionChange);
  }, [active, contentRef, reconcileOffloadedFromKnownState]);

  // Observe column width changes to invalidate stale wrapped heights cleanly,
  // then re-measure on the next frame once restored bodies have laid out.
  useEffect(() => {
    if (!active || typeof ResizeObserver === 'undefined') return undefined;
    const content = contentRef.current;
    if (!content) return undefined;
    const ro = new ResizeObserver((entries) => {
      const entry = entries[0];
      const nextWidth = entry ? entry.contentRect.width : content.clientWidth;
      if (nextWidth <= 0) return;
      if (
        measuredRef.current.width > 0 &&
        Math.abs(nextWidth - measuredRef.current.width) >= WIDTH_INVALIDATION_THRESHOLD_PX
      ) {
        measuredRef.current.width = nextWidth;
        measuredRef.current.byId.clear();
        commitHeights(EMPTY_HEIGHT_MAP);
        schedulePostCommitRemeasure();
      } else if (measuredRef.current.width === 0) {
        measuredRef.current.width = nextWidth;
      }
    });
    ro.observe(content);
    return () => {
      ro.disconnect();
    };
  }, [active, contentRef, commitHeights, schedulePostCommitRemeasure]);

  // Create / sync the shared IntersectionObserver and observe all direct `[data-message-id]` rows.
  useEffect(() => {
    const ctrl = ioControllerRef.current;
    if (measuredRef.current.scopeKey !== scopeKey) {
      measuredRef.current = {
        scopeKey,
        width: 0,
        byId: new Map(),
      };
    }

    if (!active) {
      ctrl.observer?.disconnect();
      ctrl.observer = null;
      ctrl.bucket = 0;
      nearViewportIdsRef.current.clear();
      observedElsRef.current.clear();
      return undefined;
    }

    const scroller = scrollRef.current;
    const content = contentRef.current;
    if (!scroller || !content) return undefined;

    const viewportHeight = scroller.clientHeight;
    // Bucket viewport height so minor mobile URL-bar jitters don't churn the observer.
    const overscanPx = viewportHeight > 0
      ? Math.max(MIN_OVERSCAN_PX, Math.round((viewportHeight * OVERSCAN_VIEWPORT_MULTIPLIER) / 100) * 100)
      : MIN_OVERSCAN_PX;

    if (
      !ctrl.observer ||
      ctrl.bucket !== overscanPx ||
      ctrl.scopeKey !== scopeKey
    ) {
      ctrl.observer?.disconnect();
      observedElsRef.current.clear();
      nearViewportIdsRef.current.clear();
      ctrl.bucket = overscanPx;
      ctrl.scopeKey = scopeKey;
      ctrl.observer = new IntersectionObserver(
        (entries) => {
          const entryHeights = new Map<string, number>();
          for (const entry of entries) {
            const el = entry.target as HTMLElement;
            const id = el.dataset.messageId;
            if (!id) continue;
            if (entry.isIntersecting) {
              nearViewportIdsRef.current.add(id);
              measuredRef.current.byId.delete(id);
            } else {
              nearViewportIdsRef.current.delete(id);
              if (!isPlaceholderRendered(el)) {
                const rectHeight = entry.boundingClientRect?.height ?? 0;
                if (Number.isFinite(rectHeight) && rectHeight > 0) {
                  entryHeights.set(id, rectHeight);
                }
              }
            }
          }
          reconcileOffloadedFromKnownState(entryHeights);
        },
        {
          root: scroller,
          rootMargin: `${overscanPx}px 0px ${overscanPx}px 0px`,
          threshold: 0,
        },
      );
    }

    const observer = ctrl.observer;
    const observed = observedElsRef.current;
    const currentDirectRows = new Map<string, HTMLElement>();

    // Only observe direct children with `data-message-id`. Rows nested inside opened
    // HarnessGroupItem disclosures stay mounted as user-opened disclosures.
    const children = content.children;
    for (let i = 0; i < children.length; i += 1) {
      const child = children[i];
      if (!(child instanceof HTMLElement)) continue;
      const id = child.dataset.messageId;
      if (id) currentDirectRows.set(id, child);
    }

    for (const [id, prevEl] of observed) {
      const nextEl = currentDirectRows.get(id);
      if (nextEl !== prevEl) {
        observer.unobserve(prevEl);
        observed.delete(id);
        nearViewportIdsRef.current.delete(id);
      }
    }

    for (const [id, el] of currentDirectRows) {
      if (!observed.has(id)) {
        observed.set(id, el);
        // Assume newly observed rows are near until the observer's initial delivery
        // reports them outside the overscan band with a positive measured height.
        nearViewportIdsRef.current.add(id);
        observer.observe(el);
      }
    }

    // Prune height cache entries for rows trimmed out of the retained window.
    if (measuredRef.current.byId.size > messages.length + 32) {
      for (const id of measuredRef.current.byId.keys()) {
        if (!messageById.has(id)) measuredRef.current.byId.delete(id);
      }
    }
    return undefined;
  }, [active, contentRef, scrollRef, messages, messageById, scopeKey, reconcileOffloadedFromKnownState]);

  // Re-evaluate already-off-screen rows when messages, pinnedIds, or ineligibleIds
  // change (e.g. message reference updated while offloaded, Find closed, highlight faded).
  useEffect(() => {
    if (!active || observedElsRef.current.size === 0) return undefined;
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) reconcileOffloadedFromKnownState();
    });
    return () => {
      cancelled = true;
    };
  }, [active, messages, pinnedIds, ineligibleIds, reconcileOffloadedFromKnownState]);

  // Clean up observer, retry timer, and remeasure rAF on unmount or session switch.
  useEffect(() => {
    const ctrl = ioControllerRef.current;
    const observed = observedElsRef.current;
    const near = nearViewportIdsRef.current;
    return () => {
      ctrl.observer?.disconnect();
      ctrl.observer = null;
      ctrl.bucket = 0;
      observed.clear();
      near.clear();
      if (deferredRetryTimerRef.current !== null) {
        window.clearTimeout(deferredRetryTimerRef.current);
        deferredRetryTimerRef.current = null;
      }
      if (postCommitRemeasureRafRef.current) {
        cancelAnimationFrame(postCommitRemeasureRafRef.current);
        postCommitRemeasureRafRef.current = 0;
      }
    };
  }, [sessionId]);

  return activeHeights;
}
