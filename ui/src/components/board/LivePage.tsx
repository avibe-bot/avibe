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
  open as openAsks,
  sessionDisplayTitle,
  useAsks,
  useBoard,
  useWhiteboardEnabled,
  type BoardCard,
  type BoardLane,
  type BoardPhase,
  type BoardViewModel,
  type FromPhrase,
  type GlanceAskItem,
  type GlanceLane,
  type GlanceViewModel,
  type SessionDispatchRow,
  type SessionDispatchSelf,
  type UseAsksResult,
} from '@/lib/board';
import type { BotAvatar } from '@/lib/bots';
import { useMotionPreference } from '@/lib/motion';
import { useIsMobile } from '@/lib/useIsMobile';
import { useLatestRef } from '@/lib/useLatestRef';
import { useMinute } from '@/lib/useMinute';

import { AsksListPopover } from './AsksListContainer';
import { Board, BoardPhone, HandlePill, PageTitle } from './Board';
import { Glance } from './Glance';
import { useSessionTitleWords } from './glanceHelpers';
import {
  SessionPanelContainer,
  type SessionPanelLane,
  type SessionPanelParentLink,
  type SessionPanelSession,
} from './SessionPanel';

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

function readPanelDepth(state: unknown): number {
  if (!state || typeof state !== 'object') return 0;
  const depth = (state as Record<string, unknown>).__livePanelDepth;
  return typeof depth === 'number' && Number.isFinite(depth) && depth > 0 ? Math.floor(depth) : 0;
}

/**
 * Syncs open/close state and in-panel navigation depth with React Router's history:
 * - Level 0: closed Inbox (no `__liveBoardToken`).
 * - Level 1: board open (`__liveBoardToken`, `__livePanelDepth: 0`).
 * - Level 1 + d: board open with Session panel at stack depth `d >= 1`.
 * System/browser Back steps one panel back, then closes the panel, then closes the board;
 * closing the panel or board pops all synthetic entries cleanly in one step; reload lands closed.
 */
function LivePageHistorySync({
  open,
  morphing = false,
  panelDepth = 0,
  onBackClose,
  onPanelBackToDepth,
  token: tokenProp,
}: {
  open: boolean;
  morphing?: boolean;
  panelDepth?: number;
  onBackClose: () => void;
  onPanelBackToDepth?: (depth: number) => void;
  token?: string;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const [generatedToken] = React.useState(() => `${LIVE_BOARD_BOOT_ID}:${++liveBoardTokenSeq}`);
  const token = tokenProp ?? generatedToken;
  const active = open || morphing;
  const clampedDepth = active ? Math.max(0, Math.floor(panelDepth)) : 0;
  const targetLevel = active ? 1 + clampedDepth : 0;

  const onTokenEntry = readBoardToken(location.state) === token;
  const currentLevel = onTokenEntry ? 1 + readPanelDepth(location.state) : 0;

  const prevActiveRef = React.useRef(active);
  const prevMorphingRef = React.useRef(morphing);
  const hasEntryRef = React.useRef(false);
  const pendingPopTargetRef = React.useRef<number | null>(null);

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

    if (becameInactive) {
      if (hasEntryRef.current || currentLevel > 0) {
        hasEntryRef.current = false;
        if (currentLevel > 0) {
          pendingPopTargetRef.current = 0;
          navigate(-currentLevel);
        }
      }
      return;
    }

    if (becameActive || settledOpenAfterMorph) {
      if (currentLevel === 0 && !hasEntryRef.current) {
        hasEntryRef.current = true;
        pendingPopTargetRef.current = null;
        const baseState =
          location.state && typeof location.state === 'object'
            ? (location.state as Record<string, unknown>)
            : {};
        navigate(
          { pathname: location.pathname, search: location.search, hash: location.hash },
          { state: { ...baseState, __liveBoardToken: token, __livePanelDepth: 0 } },
        );
      } else if (currentLevel > 0) {
        hasEntryRef.current = true;
        pendingPopTargetRef.current = null;
      }
      return;
    }

    if (!open || morphing) return;

    // Board is settled open: sync panel stack depth entries.
    if (targetLevel > currentLevel && currentLevel >= 1) {
      const nextDepth = currentLevel; // push 1 step at a time (currentLevel = 1 + prevDepth)
      pendingPopTargetRef.current = null;
      const baseState =
        location.state && typeof location.state === 'object'
          ? (location.state as Record<string, unknown>)
          : {};
      navigate(
        { pathname: location.pathname, search: location.search, hash: location.hash },
        { state: { ...baseState, __liveBoardToken: token, __livePanelDepth: nextDepth } },
      );
    } else if (targetLevel < currentLevel && currentLevel > 1) {
      pendingPopTargetRef.current = targetLevel;
      navigate(targetLevel - currentLevel);
    }
  }, [
    active,
    currentLevel,
    location.hash,
    location.pathname,
    location.search,
    location.state,
    morphing,
    navigate,
    open,
    targetLevel,
    token,
  ]);

  const prevLevelRef = React.useRef(currentLevel);
  // Run before paint so a history-restore Back lands closed on frame 0 with zero open/morph flash.
  React.useLayoutEffect(() => {
    const prevLevel = prevLevelRef.current;
    prevLevelRef.current = currentLevel;

    if (currentLevel < prevLevel) {
      if (pendingPopTargetRef.current !== null && currentLevel <= pendingPopTargetRef.current) {
        pendingPopTargetRef.current = null;
        if (currentLevel === 0) hasEntryRef.current = false;
        return;
      }
      pendingPopTargetRef.current = null;
      if (currentLevel === 0) {
        hasEntryRef.current = false;
        if (active) {
          onBackClose();
        }
      } else {
        onPanelBackToDepth?.(currentLevel - 1);
      }
    }
  }, [active, currentLevel, onBackClose, onPanelBackToDepth]);

  return null;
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
  /** Optional per-lane column card cap override (defaults to `deriveBoard`'s pre-folded slice). */
  fold?: number;
  selectedSessionId?: string;
  /** When true, Session cards render as buttons opening the panel instead of chat links. */
  opensPanel?: boolean;
  /** Optional open Session panel overlay (desktop floating glass side panel; phone bottom sheet). */
  panel?: React.ReactNode;
  /** Current in-panel navigation depth (0 when closed), used when `manageHistory` is true. */
  panelDepth?: number;
  onPanelBackToDepth?: (depth: number) => void;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenSession?: (sessionId: string, triggerEl?: HTMLElement | null) => void;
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
  opensPanel = false,
  panel,
  panelDepth = 0,
  onPanelBackToDepth,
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

  const glanceElement = React.useMemo(
    () => (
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
    ),
    [
      onOpenAsk,
      onOpenList,
      open,
      openListBotHandle,
      phone,
      renderAsksTrigger,
      renderGlanceTail,
      renderedGlance.allClear,
      renderedGlance.lanes,
      still,
    ],
  );

  return (
    <div
      ref={rootRef}
      data-live-page=""
      data-state={open ? 'open' : 'closed'}
      className={clsx('relative w-full', open && !phone && 'h-full', className)}
    >
      {inRouter && manageHistory && (
        <LivePageHistorySync
          open={open}
          morphing={morphing}
          panelDepth={panelDepth}
          onBackClose={handleBackClose}
          onPanelBackToDepth={onPanelBackToDepth}
        />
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
            {glanceElement}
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
            countsCut={renderedBoard.countsCut}
            botCount={renderedBoard.botCount}
            totalSessions={renderedBoard.totalSessions}
            totalCut={renderedBoard.totalCut}
            firstNonEmptyPhase={renderedBoard.firstNonEmptyPhase}
            open={open}
            picked={phonePicked}
            fold={fold}
            selected={selectedSessionId}
            opensPanel={opensPanel}
            still={still}
            now={now}
            onOpenSession={onOpenSession}
            onOpenList={onOpenList}
            renderAsks={open && renderAsksTrigger ? renderSheetBoardAsks : undefined}
          />
          {open && panel}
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
            <PageTitle
              bots={renderedBoard.botCount}
              sessions={renderedBoard.totalSessions}
              cut={renderedBoard.totalCut}
            />
            {useCompactDesktop ? (
              <BoardPhone
                lanes={renderedBoard.lanes}
                counts={renderedBoard.counts}
                countsCut={renderedBoard.countsCut}
                botCount={renderedBoard.botCount}
                totalSessions={renderedBoard.totalSessions}
                totalCut={renderedBoard.totalCut}
                firstNonEmptyPhase={renderedBoard.firstNonEmptyPhase}
                open={open}
                picked={phonePicked}
                fold={fold}
                selected={selectedSessionId}
                opensPanel={opensPanel}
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
                countsCut={renderedBoard.countsCut}
                fold={fold}
                active={open}
                selected={selectedSessionId}
                opensPanel={opensPanel}
                still={still}
                now={now}
                onOpenSession={onOpenSession}
                onOpenList={onOpenList}
                openListBotHandle={open ? openListBotHandle : null}
                renderAsks={open && renderAsksTrigger ? renderDesktopBoardAsks : undefined}
              />
            )}
          </div>
          {open && panel}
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

interface PanelSessionRef {
  id: string;
  title: string;
  /** Set when `title` is 「X 派出」: drawn on one line with only X cut. */
  titleFrom?: FromPhrase | null;
  /** Session state, or null when not yet known (never fabricated). */
  phase: BoardPhase | null;
  stateAt: string;
  line: string | null;
  lineAt?: string | null;
  waitsOn: string | null;
  hold: boolean;
  laneKey: string;
  laneBot: string | null;
  laneName: string;
  laneAvatar: BotAvatar | null;
  parentId: string | null;
  parentTitle: string | null;
}

function findBoardCardAndLane(
  boardVm: BoardViewModel,
  sessionId: string,
): { card: BoardCard; lane: BoardLane } | null {
  for (const lane of boardVm.lanes) {
    for (const column of Object.values(lane.columns)) {
      for (const card of column.sessions) {
        if (card.id === sessionId) return { card, lane };
      }
    }
  }
  return null;
}

function cardToPanelRef(card: BoardCard, lane: BoardLane): PanelSessionRef {
  return {
    id: card.id,
    title: card.title,
    titleFrom: card.titleFrom ?? null,
    phase: card.phase,
    stateAt: card.stateAt,
    line: card.line,
    lineAt: card.lineAt ?? null,
    waitsOn: card.waitsOn,
    hold: card.hold,
    laneKey: lane.key,
    laneBot: lane.bot,
    laneName: lane.name,
    laneAvatar: lane.avatar,
    parentId: card.parentId ?? null,
    parentTitle: card.parent,
  };
}

function resolveLivePanelRef(ref: PanelSessionRef, boardVm: BoardViewModel): PanelSessionRef {
  const found = findBoardCardAndLane(boardVm, ref.id);
  if (found) {
    const live = cardToPanelRef(found.card, found.lane);
    return {
      ...live,
      parentId: live.parentId ?? ref.parentId,
      parentTitle: live.parentTitle ?? ref.parentTitle,
    };
  }
  const lane = boardVm.lanes.find((item) => item.key === ref.laneKey);
  if (!lane) return ref;
  return {
    ...ref,
    laneName: lane.name,
    laneAvatar: lane.avatar,
  };
}

/**
 * Resolves a dispatching parent ONLY when `parentId` is known (never by matching title, since
 * titles can collide at scale). When the parent is not on the board, leaves `phase: null`
 * so the panel draws no fabricated mark or state label until `dispatches.self` arrives.
 */
function resolveParentTargetById(
  parentId: string | null,
  parentTitle: string | null,
  fallbackLane: Pick<PanelSessionRef, 'laneKey' | 'laneBot' | 'laneName' | 'laneAvatar'>,
  boardVm: BoardViewModel,
  untitled: string,
): PanelSessionRef | null {
  if (!parentId) return null;
  const byId = findBoardCardAndLane(boardVm, parentId);
  if (byId) return cardToPanelRef(byId.card, byId.lane);
  return {
    id: parentId,
    title: parentTitle ?? untitled,
    phase: null,
    stateAt: '',
    line: null,
    waitsOn: null,
    hold: false,
    laneKey: fallbackLane.laneKey,
    laneBot: fallbackLane.laneBot,
    laneName: fallbackLane.laneName,
    laneAvatar: fallbackLane.laneAvatar,
    parentId: null,
    parentTitle: null,
  };
}

interface LiveBoardInteractiveProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  phone: boolean;
  phonePicked?: BoardPhase;
  still: boolean;
  nowMs: number;
  visible: boolean;
  glanceVm: GlanceViewModel;
  boardVm: BoardViewModel;
  asks: UseAsksResult;
  openLaneKey: string | null;
  setOpenLaneKey: (next: string | null) => void;
  className?: string;
}

/**
 * Interactive stage owning panel stack and router history sync separately from `useBoard` /
 * `useAsks` / `deriveGlance` / `deriveBoard`, so opening or navigating inside the Session panel
 * never re-derives the board or re-renders `Glance`.
 */
function LiveBoardInteractive({
  open,
  onOpenChange,
  phone,
  phonePicked,
  still,
  nowMs,
  visible,
  glanceVm,
  boardVm,
  asks,
  openLaneKey,
  setOpenLaneKey,
  className,
}: LiveBoardInteractiveProps) {
  const location = useLocation();
  const navigate = useNavigate();
  const [historyToken] = React.useState(() => `${LIVE_BOARD_BOOT_ID}:${++liveBoardTokenSeq}`);
  const onBoardHistoryEntry = readBoardToken(location.state) === historyToken;
  const currentHistoryPanelDepth = onBoardHistoryEntry ? readPanelDepth(location.state) : 0;
  const unsavedChanges = React.useContext(UnsavedChangesContext);
  const titleWords = useSessionTitleWords();
  const { botForSession } = useBots();
  const [panelStack, setPanelStack] = React.useState<PanelSessionRef[]>([]);
  const [morphing, setMorphing] = React.useState(false);
  const lastAsksTriggerRef = React.useRef<HTMLButtonElement | null>(null);
  const lastPanelTriggerRef = React.useRef<HTMLElement | null>(null);
  const lastPanelRootIdRef = React.useRef<string | null>(null);
  const liveBackCloseRef = React.useRef<((options?: { immediate?: boolean }) => void) | null>(null);
  const navigatedAwayRef = React.useRef(false);
  const pendingChatNavRef = React.useRef<{
    to: string;
    options?: { replace?: boolean; state?: unknown };
  } | null>(null);

  React.useLayoutEffect(() => {
    const pending = pendingChatNavRef.current;
    if (!pending) return;
    if (currentHistoryPanelDepth > 0) return;
    pendingChatNavRef.current = null;
    const replace = pending.options?.replace ?? onBoardHistoryEntry;
    const navOptions =
      replace || pending.options?.state !== undefined
        ? {
            ...(replace ? { replace: true } : {}),
            ...(pending.options?.state !== undefined ? { state: pending.options.state } : {}),
          }
        : undefined;
    navigate(pending.to, navOptions);
  }, [currentHistoryPanelDepth, navigate, onBoardHistoryEntry]);

  React.useEffect(() => {
    if (!open && !morphing) {
      navigatedAwayRef.current = false;
    }
  }, [morphing, open]);

  const [prevOpen, setPrevOpen] = React.useState(open);
  if (open !== prevOpen) {
    setPrevOpen(open);
    if (!open && panelStack.length > 0) {
      setPanelStack([]);
    }
  }

  const handleOpenChange = React.useCallback(
    (nextOpen: boolean) => {
      setOpenLaneKey(null);
      if (!nextOpen) {
        setPanelStack([]);
      }
      lastAsksTriggerRef.current = null;
      navigatedAwayRef.current = false;
      onOpenChange(nextOpen);
    },
    [onOpenChange, setOpenLaneKey],
  );

  const handleOpenList = React.useCallback(
    (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => {
      lastAsksTriggerRef.current = triggerEl ?? null;
      setOpenLaneKey(botHandle ?? OTHER_SESSIONS_LANE_KEY);
    },
    [setOpenLaneKey],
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
      // Consume the board's and panel's extra Inbox history entries when navigating away to a chat
      // so pressing Back from that chat returns directly to closed Inbox with no duplicate entry.
      authorization.runNavigation(() => {
        const nav = buildNav();
        markNavigatedAwayIfOpen();
        if (currentHistoryPanelDepth > 0) {
          pendingChatNavRef.current = nav;
          // Clearing panelStack drops panelDepth to 0 so LivePageHistorySync unwinds the panel
          // history entries cleanly; our layout effect then replaces L1 with the target chat route.
          setPanelStack([]);
          return;
        }
        const replace = nav.options?.replace ?? onBoardHistoryEntry;
        const navOptions =
          replace || nav.options?.state !== undefined
            ? {
                ...(replace ? { replace: true } : {}),
                ...(nav.options?.state !== undefined ? { state: nav.options.state } : {}),
              }
            : undefined;
        navigate(nav.to, navOptions);
      });
    },
    [
      currentHistoryPanelDepth,
      markNavigatedAwayIfOpen,
      navigate,
      onBoardHistoryEntry,
      setOpenLaneKey,
      unsavedChanges,
    ],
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

  const handleOpenChat = React.useCallback(
    (sessionId: string) => {
      runAuthorizedNavigation(() => ({ to: `/chat/${encodeURIComponent(sessionId)}` }));
    },
    [runAuthorizedNavigation],
  );

  const handleOpenSession = React.useCallback(
    (sessionId: string, triggerEl?: HTMLElement | null) => {
      const found = findBoardCardAndLane(boardVm, sessionId);
      if (!found) {
        handleOpenChat(sessionId);
        return;
      }
      setOpenLaneKey(null);
      lastPanelTriggerRef.current = triggerEl ?? null;
      lastPanelRootIdRef.current = sessionId;
      setPanelStack([cardToPanelRef(found.card, found.lane)]);
    },
    [boardVm, handleOpenChat, setOpenLaneKey],
  );

  const handleClosePanel = React.useCallback(() => {
    setPanelStack([]);
  }, []);

  const handlePanelBackToDepth = React.useCallback((nextDepth: number) => {
    if (pendingChatNavRef.current) return;
    setPanelStack((prev) => (nextDepth <= 0 ? [] : prev.slice(0, nextDepth)));
  }, []);

  const restorePanelTriggerFocus = React.useCallback(() => {
    const saved = lastPanelTriggerRef.current;
    lastPanelTriggerRef.current = null;
    if (saved && saved.isConnected && !saved.closest('[inert]')) {
      saved.focus({ preventScroll: true });
      return;
    }
    const boardLayer = document.querySelector<HTMLElement>('[data-live-layer="board"]');
    const rootId = lastPanelRootIdRef.current;
    const cardFallback = rootId
      ? Array.from(boardLayer?.querySelectorAll<HTMLElement>('[data-live-card]') ?? []).find(
          (el) => el.dataset.liveCard === rootId && !el.closest('[inert]'),
        )
      : undefined;
    const fallback =
      cardFallback ??
      boardLayer?.querySelector<HTMLElement>('[data-live-handle="open"]') ??
      boardLayer?.querySelector<HTMLElement>('[data-live-title]');
    fallback?.focus({ preventScroll: true });
  }, []);

  // Return keyboard focus to the card that opened the desktop side panel once it closes.
  const panelOpen = open && panelStack.length > 0;
  const prevDesktopPanelOpenRef = React.useRef(panelOpen && !phone);
  React.useEffect(() => {
    const isDesktopPanelOpen = panelOpen && !phone;
    const wasDesktopPanelOpen = prevDesktopPanelOpenRef.current;
    prevDesktopPanelOpenRef.current = isDesktopPanelOpen;
    if (wasDesktopPanelOpen && !isDesktopPanelOpen && open && !phone) {
      restorePanelTriggerFocus();
    }
  }, [open, panelOpen, phone, restorePanelTriggerFocus]);

  const activePanelRef = React.useMemo(() => {
    if (!panelOpen) return null;
    const top = panelStack[panelStack.length - 1];
    return top ? resolveLivePanelRef(top, boardVm) : null;
  }, [boardVm, panelOpen, panelStack]);

  const activePanelSession = React.useMemo<SessionPanelSession | null>(() => {
    if (!activePanelRef) return null;
    return {
      id: activePanelRef.id,
      title: activePanelRef.title,
      titleFrom: activePanelRef.titleFrom ?? null,
      phase: activePanelRef.phase,
      stateAt: activePanelRef.stateAt,
      line: activePanelRef.line,
      lineAt: activePanelRef.lineAt ?? null,
      waitsOn: activePanelRef.waitsOn,
      hold: activePanelRef.hold,
    };
  }, [activePanelRef]);

  const activePanelLane = React.useMemo<SessionPanelLane | null>(() => {
    if (!activePanelRef) return null;
    return {
      bot: activePanelRef.laneBot,
      name: activePanelRef.laneName,
      avatar: activePanelRef.laneAvatar,
    };
  }, [activePanelRef]);

  const activePanelAsks = React.useMemo<GlanceAskItem[]>(() => {
    if (!activePanelRef || !asks.enabled) return [];
    return openAsks(asks.rows)
      .filter((row) => row.session_id === activePanelRef.id)
      .map((envelope) => ({
        kind: 'envelope',
        id: envelope.message_id,
        when: envelope.when,
        subject: envelope.subject,
        envelope,
      }));
  }, [activePanelRef, asks.enabled, asks.rows]);

  const handleOpenPanelRef = React.useCallback((nextRef: PanelSessionRef) => {
    setPanelStack((prev) => {
      if (prev.length >= 2 && prev[prev.length - 2].id === nextRef.id) {
        return prev.slice(0, -1);
      }
      return [...prev, nextRef];
    });
  }, []);

  const handleOpenDispatchRow = React.useCallback(
    (row: SessionDispatchRow) => {
      if (!activePanelRef) return;
      const onBoard = findBoardCardAndLane(boardVm, row.session_id);
      const rowTitle = sessionDisplayTitle(row.title, activePanelRef.title, titleWords);
      const nextRef: PanelSessionRef = onBoard
        ? {
            ...cardToPanelRef(onBoard.card, onBoard.lane),
            parentId: onBoard.card.parentId ?? activePanelRef.id,
            parentTitle: onBoard.card.parent ?? activePanelRef.title,
          }
        : {
            id: row.session_id,
            title: rowTitle.title,
            titleFrom: rowTitle.from,
            phase: row.state,
            stateAt: row.state_at,
            line: row.line,
            lineAt: row.line_at,
            waitsOn: null,
            hold: row.blocked,
            laneKey: activePanelRef.laneKey,
            laneBot: activePanelRef.laneBot,
            laneName: activePanelRef.laneName,
            laneAvatar: activePanelRef.laneAvatar,
            parentId: activePanelRef.id,
            parentTitle: activePanelRef.title,
          };
      handleOpenPanelRef(nextRef);
    },
    [activePanelRef, boardVm, handleOpenPanelRef, titleWords],
  );

  const buildParentLink = React.useCallback(
    (
      parentId: string | null,
      parentTitle: string | null,
      fallbackLane: Pick<PanelSessionRef, 'laneKey' | 'laneBot' | 'laneName' | 'laneAvatar'>,
    ): SessionPanelParentLink | null => {
      if (!parentId && !parentTitle) return null;
      const prev =
        parentId && panelStack.length >= 2
          ? resolveLivePanelRef(panelStack[panelStack.length - 2], boardVm)
          : null;
      const popToPrev = () =>
        setPanelStack((stack) => (stack.length > 1 ? stack.slice(0, -1) : stack));
      // A Bot's own permanent Session is the Bot: its direct dispatch names the Bot once. Opened
      // from the Bot's own panel, the Bot's name is the way back; otherwise it stays plain text.
      if (fallbackLane.laneBot && botForSession(parentId)?.handle === fallbackLane.laneBot) {
        return prev && prev.id === parentId
          ? { title: fallbackLane.laneName, onOpen: popToPrev, isLane: true }
          : null;
      }
      if (prev) {
        if (prev.id === parentId) {
          return { title: prev.title, titleFrom: prev.titleFrom ?? null, onOpen: popToPrev };
        }
      }
      const resolved = resolveParentTargetById(
        parentId,
        parentTitle,
        fallbackLane,
        boardVm,
        titleWords.untitled,
      );
      const title = resolved?.title ?? parentTitle;
      if (!title) return null;
      return {
        title,
        titleFrom: resolved?.titleFrom ?? null,
        onOpen: resolved ? () => handleOpenPanelRef(resolved) : undefined,
      };
    },
    [boardVm, botForSession, handleOpenPanelRef, panelStack, titleWords.untitled],
  );

  const activePanelParent = React.useMemo<SessionPanelParentLink | null>(() => {
    if (!activePanelRef) return null;
    return buildParentLink(activePanelRef.parentId, activePanelRef.parentTitle, activePanelRef);
  }, [activePanelRef, buildParentLink]);

  const resolveParentFromSelf = React.useCallback(
    (self: SessionDispatchSelf): SessionPanelParentLink | null => {
      if (!activePanelRef) return null;
      const parentId = self.dispatched_by_session_id ?? activePanelRef.parentId;
      const parentTitle = self.dispatched_by_title ?? activePanelRef.parentTitle;
      return buildParentLink(parentId, parentTitle, activePanelRef);
    },
    [activePanelRef, buildParentLink],
  );

  const selectedSessionId = React.useMemo(() => {
    if (!panelOpen || !activePanelRef) return undefined;
    if (findBoardCardAndLane(boardVm, activePanelRef.id)) return activePanelRef.id;
    return panelStack[0]?.id;
  }, [activePanelRef, boardVm, panelOpen, panelStack]);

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

  const handleAsksListNavigate = React.useCallback(
    (to: string, options?: { replace?: boolean; state?: unknown }) => {
      runAuthorizedNavigation(() => ({ to, options }));
    },
    [runAuthorizedNavigation],
  );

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
          onNavigate={handleAsksListNavigate}
          replaceNavigation={onBoardHistoryEntry}
          trigger={trigger}
        />
      );
    },
    [
      asks,
      handleAsksListNavigate,
      markNavigatedAwayIfOpen,
      onBoardHistoryEntry,
      openLaneKey,
      restoreSheetTriggerFocus,
      setOpenLaneKey,
    ],
  );

  const handleMountBackClose = React.useCallback(() => {
    setPanelStack([]);
    const immediate = navigatedAwayRef.current;
    navigatedAwayRef.current = false;
    if (liveBackCloseRef.current) {
      liveBackCloseRef.current(immediate ? { immediate: true } : undefined);
    } else {
      handleOpenChange(false);
    }
  }, [handleOpenChange]);

  const handlePhonePanelCloseAutoFocus = React.useCallback(
    (event: Event) => {
      event.preventDefault();
      restorePanelTriggerFocus();
    },
    [restorePanelTriggerFocus],
  );

  // On phone, keep `SessionPanelContainer` mounted whenever the board is open so Radix Dialog
  // plays `.motion-sheet` / `.motion-scrim` exit animations cleanly on close. On desktop, mount
  // the floating side panel only while open so `[data-live-panel-host]` is absent at rest.
  const panelNode =
    phone || panelOpen ? (
      <SessionPanelContainer
        session={activePanelSession}
        lane={activePanelLane}
        parent={activePanelParent}
        resolveParentFromSelf={resolveParentFromSelf}
        asks={activePanelAsks}
        form={phone ? 'sheet' : 'side'}
        enabled
        still={still}
        now={nowMs}
        onClose={handleClosePanel}
        onOpenDispatch={handleOpenDispatchRow}
        onOpenAsk={handleOpenAsk}
        onOpenChat={handleOpenChat}
        onCloseAutoFocus={phone ? handlePhonePanelCloseAutoFocus : undefined}
      />
    ) : null;

  return (
    <>
      <LivePageHistorySync
        open={open && visible}
        morphing={morphing && visible}
        panelDepth={panelOpen ? panelStack.length : 0}
        onBackClose={handleMountBackClose}
        onPanelBackToDepth={handlePanelBackToDepth}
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
          now={nowMs}
          selectedSessionId={selectedSessionId}
          opensPanel
          panel={panelNode}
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
  const { botForHandle, displayName } = useBots();
  const board = useBoard({ enabled: true });
  const asks = useAsks({ enabled: true });
  const minute = useMinute();
  const [openLaneKey, setOpenLaneKey] = React.useState<string | null>(null);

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
  const titleWords = useSessionTitleWords();
  const botSessionIdFor = React.useCallback(
    (handle: string) => botForHandle(handle)?.session_id ?? null,
    [botForHandle],
  );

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
        titleWords,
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
      titleWords,
    ],
  );

  const boardVm = React.useMemo(
    () =>
      deriveBoard({
        bots: board.bots,
        sessions: board.sessions,
        asks: asks.rows,
        asksTruncated: asks.truncated,
        omitted: board.omitted,
        omittedByState: board.omittedByState,
        titleWords,
        botSessionIdFor,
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
      board.omitted,
      board.omittedByState,
      board.sessions,
      botSessionIdFor,
      keepOtherLane,
      nameFor,
      otherName,
      titleWords,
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

  return (
    <LiveBoardInteractive
      open={open}
      onOpenChange={onOpenChange}
      phone={phone}
      phonePicked={phonePicked}
      still={still}
      nowMs={minute * 60_000}
      visible={visible}
      glanceVm={glanceVm}
      boardVm={boardVm}
      asks={asks}
      openLaneKey={openLaneKey}
      setOpenLaneKey={setOpenLaneKey}
      className={className}
    />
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
