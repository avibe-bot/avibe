// Dual-layout container for 现场 (ui/design: board/board-shipped/*; plan §4.2, §4.3, §6, §7).
// Mounts BOTH the closed summary (`Glance`) and the opened board (`Board` / `BoardPhone`) at once
// and drives the pull-open / push-closed flight between them through `BoardMorphController`
// (drag, flick, tap, mid-flight catch & reverse, reduced-motion fast cross-fade).
// At rest (`closed` / `open`), zero inline styles remain and the phone's horizontal scroll-snap is untouched.
import * as React from 'react';
import { flushSync } from 'react-dom';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { useInRouterContext, useLocation, useNavigate } from 'react-router-dom';

import { useBots } from '@/context/BotsContext';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import {
  BoardMorphController,
  OTHER_SESSIONS_LANE_KEY,
  buildAskOpenNavigation,
  deriveBoard,
  deriveGlance,
  useAsks,
  useBoard,
  useWhiteboardEnabled,
  type BoardLane,
  type BoardPhase,
  type BoardViewModel,
  type GlanceAskItem,
  type GlanceLane,
  type GlanceViewModel,
} from '@/lib/board';
import { APP_SHELL_SCROLL_ID, writeAppShellScrollTop } from '@/lib/mobileProjectsListMemory';
import { useMotionPreference } from '@/lib/motion';
import { useIsMobile } from '@/lib/useIsMobile';
import { useLatestRef } from '@/lib/useLatestRef';
import { useMinute } from '@/lib/useMinute';

import { AsksListPopover } from './AsksListContainer';
import { Board, BoardPhone, HandlePill, PageTitle } from './Board';
import { Glance } from './Glance';

/** Minimum container width (px) for the four-column desktop board; narrower containers use the phone form. */
export const BOARD_DESKTOP_MIN_WIDTH = 880;

const NOOP = () => {};

let liveBoardTokenSeq = 0;
const LIVE_BOARD_BOOT_ID = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;

function readBoardToken(state: unknown): string | null {
  if (!state || typeof state !== 'object') return null;
  const token = (state as Record<string, unknown>).__liveBoardToken;
  return typeof token === 'string' ? token : null;
}

/**
 * Syncs open/close state with React Router's history so browser/Android/iOS Back closes an open
 * board instead of leaving the Inbox, closing by pill pops that single entry (no double entries),
 * and a reload or deep link lands closed.
 */
function LivePageHistorySync({
  open,
  morphing = false,
  onBackClose,
  token: tokenProp,
}: {
  open: boolean;
  morphing?: boolean;
  onBackClose: () => void;
  token?: string;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const [generatedToken] = React.useState(() => `${LIVE_BOARD_BOOT_ID}:${++liveBoardTokenSeq}`);
  const token = tokenProp ?? generatedToken;
  const active = open || morphing;
  const prevActiveRef = React.useRef(active);
  const prevMorphingRef = React.useRef(morphing);
  const hasEntryRef = React.useRef(false);
  const poppingOwnRef = React.useRef(false);

  const onTokenEntry = readBoardToken(location.state) === token;

  React.useEffect(() => {
    const wasActive = prevActiveRef.current;
    const wasMorphing = prevMorphingRef.current;
    prevActiveRef.current = active;
    prevMorphingRef.current = morphing;

    const becameActive = !wasActive && active;
    const becameInactive = wasActive && !active;
    // If Back popped our synthetic entry and started a closing flight, then the user caught
    // the handle and reversed back to settled open, restore the single board history entry.
    const settledOpenAfterMorph = wasMorphing && !morphing && open;

    if (becameActive || settledOpenAfterMorph) {
      if (!onTokenEntry && !hasEntryRef.current) {
        hasEntryRef.current = true;
        poppingOwnRef.current = false;
        const baseState =
          location.state && typeof location.state === 'object'
            ? (location.state as Record<string, unknown>)
            : {};
        navigate(
          { pathname: location.pathname, search: location.search, hash: location.hash },
          { state: { ...baseState, __liveBoardToken: token } },
        );
      } else if (onTokenEntry) {
        hasEntryRef.current = true;
        poppingOwnRef.current = false;
      }
    } else if (becameInactive && (hasEntryRef.current || onTokenEntry)) {
      hasEntryRef.current = false;
      if (onTokenEntry) {
        poppingOwnRef.current = true;
        navigate(-1);
      }
    }
  }, [
    active,
    location.hash,
    location.pathname,
    location.search,
    location.state,
    morphing,
    navigate,
    onTokenEntry,
    open,
    token,
  ]);

  const prevOnTokenRef = React.useRef(onTokenEntry);
  // Run before paint so a history-restore Back lands closed on frame 0 with zero open/morph flash.
  React.useLayoutEffect(() => {
    const wasOnToken = prevOnTokenRef.current;
    prevOnTokenRef.current = onTokenEntry;

    if (wasOnToken && !onTokenEntry) {
      if (poppingOwnRef.current) {
        poppingOwnRef.current = false;
        return;
      }
      hasEntryRef.current = false;
      if (active) {
        onBackClose();
      }
    }
  }, [active, onBackClose, onTokenEntry]);

  return null;
}

function scrollOwner(root: HTMLElement): HTMLElement | null {
  const shell = root.closest<HTMLElement>(`#${APP_SHELL_SCROLL_ID}`);
  return shell && getComputedStyle(shell).overflowY !== 'visible'
    ? shell
    : (root.ownerDocument.scrollingElement as HTMLElement | null);
}

/**
 * Mark every non-ancestor sibling up to the app root (just below `document.body`) `inert` while
 * the full-screen phone board dialog is open, leaving `document.body` portals (such as Radix
 * sheets) and the `[data-live-plates]` / `[data-live-handle-layer]` flight holders untouched so
 * mid-flight closing catch and the morph input shield stay hit-testable. Restores only the
 * elements this call changed.
 */
function inertSiblingsOutside(target: HTMLElement): () => void {
  const touched: HTMLElement[] = [];
  let node: HTMLElement | null = target;
  while (node && node.parentElement && node.parentElement !== target.ownerDocument.body) {
    const parent: HTMLElement = node.parentElement;
    for (const child of Array.from(parent.children)) {
      if (
        child !== node &&
        child instanceof HTMLElement &&
        !child.inert &&
        !child.hasAttribute('data-live-plates') &&
        !child.hasAttribute('data-live-handle-layer')
      ) {
        child.inert = true;
        touched.push(child);
      }
    }
    node = parent;
  }
  return () => {
    for (const el of touched) {
      el.inert = false;
    }
  };
}

function useContainerWidth(ref: React.RefObject<HTMLElement | null>, enabled: boolean): number | null {
  const [width, setWidth] = React.useState<number | null>(null);

  React.useLayoutEffect(() => {
    if (!enabled) return;
    const el = ref.current;
    if (!el) return;

    const read = (next: number) => {
      if (next > 0) {
        const rounded = Math.round(next);
        setWidth((prev) => (prev === rounded ? prev : rounded));
      }
    };

    read(el.getBoundingClientRect().width || el.clientWidth);

    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (entry) read(entry.contentRect.width);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [enabled, ref]);

  return enabled ? width : null;
}

export interface LiveAsksTriggerOptions {
  /** True when opened from `BoardPhone` (phone or narrow desktop): render as a bottom sheet. */
  sheet?: boolean;
}

export interface LivePageProps {
  glance: GlanceViewModel;
  board: BoardViewModel;
  /** False shows `Glance`; true shows `Board` (desktop) or `BoardPhone` (phone / narrow desktop). */
  open: boolean;
  /** Toggle handler wired to the summary foot handle (展开) and the open board pill (收起). */
  onOpenChange: (open: boolean) => void;
  phone?: boolean;
  /** Optional explicit phone column (for static captures and tests); defaults to `board.firstNonEmptyPhase`. */
  phonePicked?: BoardPhase;
  /** Render working dots still at full opacity (for static captures). */
  still?: boolean;
  /** Reference epoch (ms) for relative timestamps on full cards. */
  now?: number;
  /** Optional desktop quiet-column card cap override (defaults to `deriveBoard`'s pre-folded slice). */
  fold?: number;
  selectedSessionId?: string;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenSession?: (sessionId: string) => void;
  onOpenList?: (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => void;
  openListBotHandle?: string | null;
  renderAsksTrigger?: (
    botHandle: string | null,
    trigger: React.ReactElement,
    options?: LiveAsksTriggerOptions,
  ) => React.ReactNode;
  /** Sync open/close with Router history (defaults to true; `LiveBoardMount` lifts it above visibility gating). */
  manageHistory?: boolean;
  /** Optional flight-state observer for parents that lift `LivePageHistorySync`. */
  onMorphingChange?: (morphing: boolean) => void;
  /** Optional ref populated with a Back-close handler (smooth reversal or immediate history-restore close). */
  backCloseRef?: React.MutableRefObject<((options?: { immediate?: boolean }) => void) | null>;
  className?: string;
}

/**
 * Props-only container mounting BOTH `Glance` and `Board`/`BoardPhone` simultaneously,
 * driven by `BoardMorphController` for pull-open drag, flick, tap, and reduced-motion cross-fade.
 */
export function LivePage({
  glance,
  board,
  open,
  onOpenChange,
  phone = false,
  phonePicked,
  still = false,
  now,
  fold,
  selectedSessionId,
  onOpenAsk,
  onOpenSession,
  onOpenList,
  openListBotHandle = null,
  renderAsksTrigger,
  manageHistory = true,
  onMorphingChange,
  backCloseRef,
  className,
}: LivePageProps) {
  const { t } = useTranslation();
  const inRouter = useInRouterContext();
  const rootRef = React.useRef<HTMLDivElement>(null);
  const phoneDialogRef = React.useRef<HTMLDivElement>(null);
  const containerWidth = useContainerWidth(rootRef, !phone);
  const useCompactDesktop = !phone && containerWidth !== null && containerWidth < BOARD_DESKTOP_MIN_WIDTH;
  const { reduced } = useMotionPreference();
  const phoneRef = useLatestRef(phone);
  const reducedRef = useLatestRef(reduced);
  const onOpenChangeRef = useLatestRef(onOpenChange);
  const onMorphingChangeRef = useLatestRef(onMorphingChange);
  const openRef = useLatestRef(open);
  const controllerRef = React.useRef<BoardMorphController | null>(null);
  const [morphing, setMorphing] = React.useState(false);
  // While a pull-open / push-closed flight is running or held, keep summary and board on
  // the feed snapshot they had when the flight began; apply any deferred change once the
  // flight settles at rest so it travels with its arrival cue like any other live update.
  const latestAtRestFeedRef = React.useRef<{ glance: GlanceViewModel; board: BoardViewModel }>({
    glance,
    board,
  });
  const [heldFeed, setHeldFeed] = React.useState<{
    glance: GlanceViewModel;
    board: BoardViewModel;
  } | null>(null);

  React.useLayoutEffect(() => {
    if (!morphing && heldFeed === null) {
      latestAtRestFeedRef.current = { glance, board };
    }
  }, [board, glance, heldFeed, morphing]);

  const renderedGlance = heldFeed?.glance ?? glance;
  const renderedBoard = heldFeed?.board ?? board;

  React.useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return undefined;
    const setMorphFlag = (next: boolean) => {
      if (next) {
        setHeldFeed((prev) => prev ?? latestAtRestFeedRef.current);
      }
      setMorphing(next);
      onMorphingChangeRef.current?.(next);
    };
    const controller = new BoardMorphController({
      getPhone: () => phoneRef.current,
      getReduced: () => reducedRef.current,
      onCommit: (nextOpen, fromLifecycle) => {
        if (fromLifecycle) {
          setMorphFlag(false);
          onOpenChangeRef.current(nextOpen);
          queueMicrotask(() => {
            if (controllerRef.current === controller && controller.getState() !== 'morph') {
              setHeldFeed(null);
            }
          });
        } else {
          flushSync(() => {
            setMorphFlag(false);
            onOpenChangeRef.current(nextOpen);
          });
          // Commit 1 (`open = nextOpen`, `morphing = false`, pre-flight feed) is now in the DOM;
          // releasing `heldFeed` applies any deferred feed at rest so it travels with its cue.
          setHeldFeed(null);
        }
      },
      // Plain setState at drag start (no flushSync on the first drag frame).
      onStateChange: (nextState) => {
        setMorphFlag(nextState === 'morph');
      },
    });
    controllerRef.current = controller;
    controller.mount(root, openRef.current);
    return () => {
      controller.unmount();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
      onMorphingChangeRef.current?.(false);
    };
  }, [onMorphingChangeRef, onOpenChangeRef, openRef, phoneRef, reducedRef]);

  React.useLayoutEffect(() => {
    controllerRef.current?.syncOpen(open);
  }, [open]);

  const handleBackClose = React.useCallback(
    (options?: { immediate?: boolean }) => {
      if (controllerRef.current) {
        if (options?.immediate) {
          controllerRef.current.closeImmediately();
        } else {
          controllerRef.current.cancelDragAndClose();
        }
      } else {
        onOpenChangeRef.current(false);
      }
    },
    [onOpenChangeRef],
  );

  React.useLayoutEffect(() => {
    if (!backCloseRef) return undefined;
    backCloseRef.current = handleBackClose;
    return () => {
      if (backCloseRef.current === handleBackClose) {
        backCloseRef.current = null;
      }
    };
  }, [backCloseRef, handleBackClose]);

  const prevOpenForScrollRef = React.useRef(open);
  React.useLayoutEffect(() => {
    const wasOpen = prevOpenForScrollRef.current;
    prevOpenForScrollRef.current = open;
    if (wasOpen && !open && !phone && rootRef.current) {
      writeAppShellScrollTop(scrollOwner(rootRef.current), 0);
    }
  }, [open, phone]);

  // Move focus cleanly across open/close transitions so inerting the outgoing layer never drops focus to body.
  const prevOpenForFocusRef = React.useRef(open);
  React.useEffect(() => {
    const wasOpen = prevOpenForFocusRef.current;
    prevOpenForFocusRef.current = open;
    if (wasOpen === open) return;
    const root = rootRef.current;
    if (!root) return;
    if (open) {
      const target =
        root.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-title]') ??
        root.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-handle="open"]');
      target?.focus({ preventScroll: true });
    } else {
      const target = root.querySelector<HTMLElement>(
        '[data-live-layer="glance"] [data-live-handle="closed"]',
      );
      target?.focus({ preventScroll: true });
    }
  }, [open]);

  // Keep the rest of the app shell (brand header, tab bar, etc.) inert while the full-screen phone board dialog is open.
  React.useEffect(() => {
    if (!phone || !open || !phoneDialogRef.current) return;
    return inertSiblingsOutside(phoneDialogRef.current);
  }, [open, phone]);
  const renderGlanceTail = React.useCallback(
    (lane: GlanceLane, trigger: React.ReactElement) =>
      renderAsksTrigger ? renderAsksTrigger(lane.handle, trigger) : trigger,
    [renderAsksTrigger],
  );

  const renderDesktopBoardAsks = React.useCallback(
    (lane: BoardLane, trigger: React.ReactElement) =>
      renderAsksTrigger ? renderAsksTrigger(lane.bot, trigger) : trigger,
    [renderAsksTrigger],
  );

  const renderSheetBoardAsks = React.useCallback(
    (lane: BoardLane, trigger: React.ReactElement) =>
      renderAsksTrigger ? renderAsksTrigger(lane.bot, trigger, { sheet: true }) : trigger,
    [renderAsksTrigger],
  );

  return (
    <div
      ref={rootRef}
      data-live-page=""
      data-state={open ? 'open' : 'closed'}
      className={clsx('@container relative w-full', open && !phone && 'h-full', className)}
    >
      {inRouter && manageHistory && (
        <LivePageHistorySync open={open} morphing={morphing} onBackClose={handleBackClose} />
      )}
      {/* Phone full-screen aurora backdrop (fades over BrandHeader, TabBar, and Inbox during morph). */}
      {phone && (
        <div
          data-live-backdrop=""
          aria-hidden="true"
          className={clsx(
            'page-glow-console pointer-events-none fixed inset-0 z-[44]',
            !open && 'invisible',
          )}
        />
      )}

      {/* Animated two-layer glass plates holder (empty at rest). */}
      <div
        data-live-plates=""
        aria-hidden="true"
        className={clsx('pointer-events-none fixed inset-0', phone ? 'z-[45]' : 'z-20')}
      />

      {/* Layer A: Closed summary (`Glance`). Always mounted and measurable; capped at Inbox width on desktop. */}
      <div data-live-layer-slot="glance" className="w-full">
        <div
          data-live-layer="glance"
          aria-hidden={open || undefined}
          inert={open || undefined}
          className={clsx(
            'w-full',
            open && 'pointer-events-none invisible',
            open && !phone && 'absolute inset-x-0 top-0 h-0 overflow-hidden',
          )}
        >
          <div className="mx-auto w-full max-w-4xl">
            <Glance
              lanes={renderedGlance.lanes}
              allClear={renderedGlance.allClear}
              phone={phone}
              active={!open}
              still={still}
              onOpenAsk={onOpenAsk}
              onOpenList={onOpenList}
              openListBotHandle={open ? null : openListBotHandle}
              renderTail={!open && renderAsksTrigger ? renderGlanceTail : undefined}
              onExpand={NOOP}
            />
          </div>
        </div>
      </div>

      {/* Layer B: Opened board (`BoardPhone` full-screen dialog on phone; `Board` or compact `BoardPhone` on desktop). */}
      {phone ? (
        <div
          ref={phoneDialogRef}
          data-live-layer="board"
          role={open ? 'dialog' : undefined}
          aria-modal={open ? true : undefined}
          aria-label={open ? t('live.title') : undefined}
          aria-hidden={!open || undefined}
          inert={!open || undefined}
          className={clsx(
            'fixed inset-0 z-[45] flex flex-col overflow-hidden text-foreground',
            !open && 'pointer-events-none invisible',
          )}
        >
          <BoardPhone
            lanes={renderedBoard.lanes}
            counts={renderedBoard.counts}
            botCount={renderedBoard.botCount}
            totalSessions={renderedBoard.totalSessions}
            firstNonEmptyPhase={renderedBoard.firstNonEmptyPhase}
            open={open}
            picked={phonePicked}
            selected={selectedSessionId}
            still={still}
            now={now}
            onOpenSession={onOpenSession}
            onOpenList={onOpenList}
            renderAsks={open && renderAsksTrigger ? renderSheetBoardAsks : undefined}
          />
        </div>
      ) : (
        <div
          data-live-layer="board"
          data-live-compact={useCompactDesktop ? 'true' : undefined}
          aria-hidden={!open || undefined}
          inert={!open || undefined}
          className={clsx(
            'w-full',
            open
              ? 'relative flex min-h-[calc(100dvh-4rem)] flex-col gap-3.5'
              : 'pointer-events-none invisible absolute inset-x-0 top-0 h-0 overflow-hidden',
          )}
        >
          <div className="flex w-full flex-col gap-3.5 pb-6">
            <PageTitle bots={renderedBoard.botCount} sessions={renderedBoard.totalSessions} />
            {useCompactDesktop ? (
              <BoardPhone
                lanes={renderedBoard.lanes}
                counts={renderedBoard.counts}
                botCount={renderedBoard.botCount}
                totalSessions={renderedBoard.totalSessions}
                firstNonEmptyPhase={renderedBoard.firstNonEmptyPhase}
                open={open}
                picked={phonePicked}
                selected={selectedSessionId}
                embedded
                still={still}
                now={now}
                onOpenSession={onOpenSession}
                onOpenList={onOpenList}
                renderAsks={open && renderAsksTrigger ? renderSheetBoardAsks : undefined}
                className="-mx-4"
              />
            ) : (
              <Board
                lanes={renderedBoard.lanes}
                counts={renderedBoard.counts}
                fold={fold}
                active={open}
                selected={selectedSessionId}
                still={still}
                now={now}
                onOpenSession={onOpenSession}
                onOpenList={onOpenList}
                openListBotHandle={open ? openListBotHandle : null}
                renderAsks={open && renderAsksTrigger ? renderDesktopBoardAsks : undefined}
              />
            )}
          </div>
          <div
            data-live-handle-bar=""
            className="pointer-events-none sticky bottom-[calc(0.875rem+env(safe-area-inset-bottom))] z-20 mt-auto flex justify-center"
          >
            <HandlePill className="pointer-events-auto relative" />
          </div>
        </div>
      )}

      {/* Moving handle overlay (empty at rest): sits above both Glance and Board layouts during
          morph so the handle's opaque plate and words always travel together over every card. */}
      <div
        data-live-handle-layer=""
        aria-hidden="true"
        className={clsx('pointer-events-none fixed inset-0', phone ? 'z-[48]' : 'z-[35]')}
      />
    </div>
  );
}

export interface LiveBoardMountProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Override `useWhiteboardEnabled()` (for tests and isolated captures). */
  enabled?: boolean;
  /** Override mobile layout detection (defaults to `useIsMobile()`). */
  phone?: boolean;
  /** Optional explicit phone column (for static captures and tests). */
  phonePicked?: BoardPhase;
  /** Render working dots still at full opacity (for static captures). */
  still?: boolean;
  className?: string;
}

function LiveBoardMountActive({
  open,
  onOpenChange,
  phone: phoneOverride,
  phonePicked,
  still = false,
  className,
}: Omit<LiveBoardMountProps, 'enabled'>) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const phone = phoneOverride ?? isMobile;
  const location = useLocation();
  const navigate = useNavigate();
  const [historyToken] = React.useState(() => `${LIVE_BOARD_BOOT_ID}:${++liveBoardTokenSeq}`);
  const onBoardHistoryEntry = readBoardToken(location.state) === historyToken;
  const unsavedChanges = React.useContext(UnsavedChangesContext);
  const { botForHandle, displayName } = useBots();
  const board = useBoard({ enabled: true });
  const asks = useAsks({ enabled: true });
  const minute = useMinute();
  const [openLaneKey, setOpenLaneKey] = React.useState<string | null>(null);
  const [morphing, setMorphing] = React.useState(false);
  const lastAsksTriggerRef = React.useRef<HTMLButtonElement | null>(null);
  const liveBackCloseRef = React.useRef<((options?: { immediate?: boolean }) => void) | null>(null);
  const navigatedAwayRef = React.useRef(false);

  React.useEffect(() => {
    if (!open && !morphing) {
      navigatedAwayRef.current = false;
    }
  }, [morphing, open]);

  const avatarFor = React.useCallback(
    (handle: string) => botForHandle(handle)?.avatar ?? null,
    [botForHandle],
  );
  const nameFor = React.useCallback(
    (handle: string, fallback: string) => {
      const found = botForHandle(handle);
      return found ? displayName(found) : fallback;
    },
    [botForHandle, displayName],
  );

  const dismissedLaneKey = asks.lastDismissed
    ? ((asks.lastDismissed.lane_bot_handle ?? asks.lastDismissed.bot_handle) ??
      OTHER_SESSIONS_LANE_KEY)
    : null;
  const keepLaneKey =
    openLaneKey !== null && dismissedLaneKey === openLaneKey ? openLaneKey : null;
  const keepOtherLane = keepLaneKey === OTHER_SESSIONS_LANE_KEY;
  const otherName = t('live.asks.others');

  const glanceVm = React.useMemo(
    () =>
      deriveGlance({
        bots: board.bots,
        sessions: board.sessions,
        asks: asks.rows,
        asksReady: asks.enabled,
        asksTruncated: asks.truncated,
        avatarFor,
        nameFor,
        otherName,
        keepOtherLane,
        keepLaneKey,
      }),
    [
      asks.enabled,
      asks.rows,
      asks.truncated,
      avatarFor,
      board.bots,
      board.sessions,
      keepLaneKey,
      keepOtherLane,
      nameFor,
      otherName,
    ],
  );

  const boardVm = React.useMemo(
    () =>
      deriveBoard({
        bots: board.bots,
        sessions: board.sessions,
        asks: asks.rows,
        asksTruncated: asks.truncated,
        avatarFor,
        nameFor,
        otherName,
        keepOtherLane,
      }),
    [
      asks.rows,
      asks.truncated,
      avatarFor,
      board.bots,
      board.sessions,
      keepOtherLane,
      nameFor,
      otherName,
    ],
  );

  const keepOpenForList =
    openLaneKey !== null &&
    (open
      ? boardVm.lanes.some((lane) => lane.key === openLaneKey)
      : glanceVm.lanes.some((lane) => lane.id === openLaneKey));
  const visible = board.enabled && ((glanceVm.visible && boardVm.visible) || keepOpenForList);

  // Never strand the Inbox hidden if the board feed turns off or empties while open.
  React.useEffect(() => {
    if (open && !visible && !board.loading) {
      onOpenChange(false);
    }
  }, [board.loading, onOpenChange, open, visible]);

  const handleOpenChange = React.useCallback(
    (nextOpen: boolean) => {
      setOpenLaneKey(null);
      lastAsksTriggerRef.current = null;
      navigatedAwayRef.current = false;
      onOpenChange(nextOpen);
    },
    [onOpenChange],
  );

  const handleOpenList = React.useCallback(
    (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => {
      lastAsksTriggerRef.current = triggerEl ?? null;
      setOpenLaneKey(botHandle ?? OTHER_SESSIONS_LANE_KEY);
    },
    [],
  );

  const markNavigatedAwayIfOpen = React.useCallback(() => {
    if (open || morphing || onBoardHistoryEntry) {
      navigatedAwayRef.current = true;
    }
  }, [morphing, onBoardHistoryEntry, open]);

  const runAuthorizedNavigation = React.useCallback(
    (buildNav: () => { to: string; options?: { replace?: boolean; state?: unknown } }) => {
      const authorization = unsavedChanges
        ? unsavedChanges.authorizeRouteAction()
        : { runNavigation: (go: () => void) => go() };
      if (!authorization) return;
      setOpenLaneKey(null);
      lastAsksTriggerRef.current = null;
      // Consume the board's extra Inbox history entry when navigating away to a chat so
      // pressing Back from that chat returns directly to closed Inbox with no duplicate entry.
      authorization.runNavigation(() => {
        const nav = buildNav();
        const replace = nav.options?.replace ?? onBoardHistoryEntry;
        const navOptions =
          replace || nav.options?.state !== undefined
            ? {
                ...(replace ? { replace: true } : {}),
                ...(nav.options?.state !== undefined ? { state: nav.options.state } : {}),
              }
            : undefined;
        markNavigatedAwayIfOpen();
        navigate(nav.to, navOptions);
      });
    },
    [markNavigatedAwayIfOpen, navigate, onBoardHistoryEntry, unsavedChanges],
  );

  const handleOpenAsk = React.useCallback(
    (ask: GlanceAskItem) => {
      if (ask.kind === 'envelope') {
        runAuthorizedNavigation(() =>
          buildAskOpenNavigation(ask.envelope, asks.openRow, {
            replace: onBoardHistoryEntry,
          }),
        );
      }
    },
    [asks, onBoardHistoryEntry, runAuthorizedNavigation],
  );

  const handleOpenSession = React.useCallback(
    (sessionId: string) => {
      runAuthorizedNavigation(() => ({ to: `/chat/${encodeURIComponent(sessionId)}` }));
    },
    [runAuthorizedNavigation],
  );

  const restoreSheetTriggerFocus = React.useCallback((laneKey: string, event: Event) => {
    event.preventDefault();
    const saved = lastAsksTriggerRef.current;
    lastAsksTriggerRef.current = null;
    if (saved && saved.isConnected && !saved.closest('[inert]')) {
      saved.focus({ preventScroll: true });
      return;
    }
    const boardLayer = document.querySelector<HTMLElement>('[data-live-layer="board"]');
    const fallbackTrigger = Array.from(
      boardLayer?.querySelectorAll<HTMLButtonElement>('[data-board-asks]') ?? [],
    ).find((el) => el.dataset.boardAsks === laneKey && !el.closest('[inert]'));
    const fallback =
      fallbackTrigger ??
      boardLayer?.querySelector<HTMLElement>('[data-live-handle="open"]') ??
      boardLayer?.querySelector<HTMLElement>('[data-live-title]');
    fallback?.focus({ preventScroll: true });
  }, []);

  const renderAsksTrigger = React.useCallback(
    (botHandle: string | null, trigger: React.ReactElement, options?: LiveAsksTriggerOptions) => {
      const laneKey = botHandle ?? OTHER_SESSIONS_LANE_KEY;
      const useSheet = options?.sheet === true;
      return (
        <AsksListPopover
          open={openLaneKey === laneKey}
          onOpenChange={(nextOpen) => setOpenLaneKey(nextOpen ? laneKey : null)}
          botHandle={botHandle}
          enabled
          phone={useSheet ? true : undefined}
          asksState={asks}
          align="end"
          onCloseAutoFocus={
            useSheet ? (event) => restoreSheetTriggerFocus(laneKey, event) : undefined
          }
          onBeforeNavigate={markNavigatedAwayIfOpen}
          replaceNavigation={onBoardHistoryEntry}
          trigger={trigger}
        />
      );
    },
    [asks, markNavigatedAwayIfOpen, onBoardHistoryEntry, openLaneKey, restoreSheetTriggerFocus],
  );

  const handleMountBackClose = React.useCallback(() => {
    const immediate = navigatedAwayRef.current;
    navigatedAwayRef.current = false;
    if (liveBackCloseRef.current) {
      liveBackCloseRef.current(immediate ? { immediate: true } : undefined);
    } else {
      handleOpenChange(false);
    }
  }, [handleOpenChange]);

  return (
    <>
      <LivePageHistorySync
        open={open && visible}
        morphing={morphing && visible}
        onBackClose={handleMountBackClose}
        token={historyToken}
      />
      {visible && (
        <LivePage
          glance={glanceVm}
          board={boardVm}
          open={open}
          onOpenChange={handleOpenChange}
          phone={phone}
          phonePicked={phonePicked}
          still={still}
          now={minute * 60_000}
          onOpenAsk={handleOpenAsk}
          onOpenSession={handleOpenSession}
          onOpenList={asks.enabled ? handleOpenList : undefined}
          openListBotHandle={openLaneKey}
          renderAsksTrigger={asks.enabled ? renderAsksTrigger : undefined}
          manageHistory={false}
          onMorphingChange={setMorphing}
          backCloseRef={liveBackCloseRef}
          className={className}
        />
      )}
    </>
  );
}

/**
 * Page-level mount for 现场 (`Glance` + four-column `Board` / `BoardPhone`) on `InboxPage`.
 * Completely inert (renders nothing, makes zero requests) when `session-whiteboard` is off.
 */
export const LiveBoardMount = React.memo(function LiveBoardMount({
  open,
  onOpenChange,
  enabled,
  phone,
  phonePicked,
  still,
  className,
}: LiveBoardMountProps) {
  const whiteboardEnabled = useWhiteboardEnabled();
  const active = enabled ?? whiteboardEnabled;
  if (!active) return null;
  return (
    <LiveBoardMountActive
      open={open}
      onOpenChange={onOpenChange}
      phone={phone}
      phonePicked={phonePicked}
      still={still}
      className={className}
    />
  );
});
