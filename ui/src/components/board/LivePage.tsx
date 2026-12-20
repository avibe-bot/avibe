// Dual-layout container for 现场 (ui/design: board/board-shipped/*; plan §4.2, §4.3, §6, §7).
// Mounts BOTH the closed summary (`Glance`) and the opened board (`Board` / `BoardPhone`) at once
// and switches between them via an explicit `open: boolean` (instant, no animation).
// Both layouts remain DOM-measurable (`visibility: hidden`, never `display: none`) with stable
// `data-live-bot`, `data-live-session`, and `data-live-count` attributes so PR C2 can drive the
// flight transition between them without restructuring the tree.
import * as React from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { useInRouterContext, useLocation, useNavigate } from 'react-router-dom';

import { useBots } from '@/context/BotsContext';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import {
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
import { useIsMobile } from '@/lib/useIsMobile';
import { useMinute } from '@/lib/useMinute';

import { AsksListPopover } from './AsksListContainer';
import { Board, BoardPhone, HandlePill, PageTitle } from './Board';
import { Glance } from './Glance';

/** Minimum container width (px) for the four-column desktop board; narrower containers use the phone form. */
export const BOARD_DESKTOP_MIN_WIDTH = 880;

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
  onOpenChange,
  token: tokenProp,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  token?: string;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const [generatedToken] = React.useState(() => `${LIVE_BOARD_BOOT_ID}:${++liveBoardTokenSeq}`);
  const token = tokenProp ?? generatedToken;
  const prevOpenRef = React.useRef(open);
  const hasEntryRef = React.useRef(false);
  const poppingOwnRef = React.useRef(false);

  const onTokenEntry = readBoardToken(location.state) === token;

  React.useEffect(() => {
    const wasOpen = prevOpenRef.current;
    prevOpenRef.current = open;
    if (wasOpen === open) return;

    if (open) {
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
    } else if (hasEntryRef.current || onTokenEntry) {
      hasEntryRef.current = false;
      if (onTokenEntry) {
        poppingOwnRef.current = true;
        navigate(-1);
      }
    }
  }, [
    location.hash,
    location.pathname,
    location.search,
    location.state,
    navigate,
    onTokenEntry,
    open,
    token,
  ]);

  const prevOnTokenRef = React.useRef(onTokenEntry);
  React.useEffect(() => {
    const wasOnToken = prevOnTokenRef.current;
    prevOnTokenRef.current = onTokenEntry;

    if (wasOnToken && !onTokenEntry) {
      if (poppingOwnRef.current) {
        poppingOwnRef.current = false;
        return;
      }
      hasEntryRef.current = false;
      if (open) {
        onOpenChange(false);
      }
    }
  }, [onOpenChange, onTokenEntry, open]);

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
 * sheets) untouched. Restores only the elements this call changed.
 */
function inertSiblingsOutside(target: HTMLElement): () => void {
  const touched: HTMLElement[] = [];
  let node: HTMLElement | null = target;
  while (node && node.parentElement && node.parentElement !== target.ownerDocument.body) {
    const parent: HTMLElement = node.parentElement;
    for (const child of Array.from(parent.children)) {
      if (child !== node && child instanceof HTMLElement && !child.inert) {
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
    botHandle: string,
    trigger: React.ReactElement,
    options?: LiveAsksTriggerOptions,
  ) => React.ReactNode;
  /** Sync open/close with Router history (defaults to true; `LiveBoardMount` lifts it above visibility gating). */
  manageHistory?: boolean;
  className?: string;
}

/**
 * Props-only container mounting BOTH `Glance` and `Board`/`BoardPhone` simultaneously.
 * Toggles instantaneously on `open` with zero animation library dependency.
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
  className,
}: LivePageProps) {
  const { t } = useTranslation();
  const inRouter = useInRouterContext();
  const rootRef = React.useRef<HTMLDivElement>(null);
  const phoneDialogRef = React.useRef<HTMLDivElement>(null);
  const containerWidth = useContainerWidth(rootRef, !phone);
  const useCompactDesktop = !phone && containerWidth !== null && containerWidth < BOARD_DESKTOP_MIN_WIDTH;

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
      renderAsksTrigger && lane.handle !== null ? renderAsksTrigger(lane.handle, trigger) : trigger,
    [renderAsksTrigger],
  );

  const renderDesktopBoardAsks = React.useCallback(
    (lane: BoardLane, trigger: React.ReactElement) =>
      renderAsksTrigger && lane.bot !== null ? renderAsksTrigger(lane.bot, trigger) : trigger,
    [renderAsksTrigger],
  );

  const renderSheetBoardAsks = React.useCallback(
    (lane: BoardLane, trigger: React.ReactElement) =>
      renderAsksTrigger && lane.bot !== null
        ? renderAsksTrigger(lane.bot, trigger, { sheet: true })
        : trigger,
    [renderAsksTrigger],
  );

  const handleExpand = React.useCallback(() => onOpenChange(true), [onOpenChange]);
  const handleCollapse = React.useCallback(() => onOpenChange(false), [onOpenChange]);

  return (
    <div
      ref={rootRef}
      data-live-page=""
      data-state={open ? 'open' : 'closed'}
      className={clsx('@container relative w-full', open && !phone && 'h-full', className)}
    >
      {inRouter && manageHistory && (
        <LivePageHistorySync open={open} onOpenChange={onOpenChange} />
      )}
      {/* Layer A: Closed summary (`Glance`). Always mounted and measurable; capped at Inbox width on desktop. */}
      <div
        data-live-layer="glance"
        aria-hidden={open || undefined}
        inert={open || undefined}
        className={clsx(
          'mx-auto w-full max-w-4xl',
          open && 'pointer-events-none invisible',
          open && !phone && 'absolute inset-x-0 top-0 h-0 overflow-hidden',
        )}
      >
        <Glance
          lanes={glance.lanes}
          allClear={glance.allClear}
          phone={phone}
          still={still}
          onOpenAsk={onOpenAsk}
          onOpenList={onOpenList}
          openListBotHandle={open ? null : openListBotHandle}
          renderTail={!open && renderAsksTrigger ? renderGlanceTail : undefined}
          onExpand={handleExpand}
        />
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
            'page-glow-console fixed inset-0 z-[45] flex flex-col overflow-hidden pt-[env(safe-area-inset-top)] text-foreground',
            !open && 'pointer-events-none invisible',
          )}
        >
          <BoardPhone
            lanes={board.lanes}
            counts={board.counts}
            botCount={board.botCount}
            totalSessions={board.totalSessions}
            firstNonEmptyPhase={board.firstNonEmptyPhase}
            open={open}
            picked={phonePicked}
            selected={selectedSessionId}
            still={still}
            now={now}
            onOpenSession={onOpenSession}
            onOpenList={onOpenList}
            renderAsks={open && renderAsksTrigger ? renderSheetBoardAsks : undefined}
            onCollapse={handleCollapse}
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
              ? 'relative flex min-h-full flex-col gap-3.5'
              : 'pointer-events-none invisible absolute inset-x-0 top-0 h-0 overflow-hidden',
          )}
        >
          <div className="flex w-full flex-col gap-3.5 pb-6">
            <PageTitle bots={board.botCount} sessions={board.totalSessions} />
            {useCompactDesktop ? (
              <BoardPhone
                lanes={board.lanes}
                counts={board.counts}
                botCount={board.botCount}
                totalSessions={board.totalSessions}
                firstNonEmptyPhase={board.firstNonEmptyPhase}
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
                lanes={board.lanes}
                counts={board.counts}
                fold={fold}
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
          <div className="pointer-events-none sticky bottom-3.5 z-20 mt-auto flex justify-center">
            <HandlePill onClick={handleCollapse} className="pointer-events-auto" />
          </div>
        </div>
      )}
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
  const [openBotHandle, setOpenBotHandle] = React.useState<string | null>(null);
  const lastAsksTriggerRef = React.useRef<HTMLButtonElement | null>(null);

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

  const glanceVm = React.useMemo(
    () =>
      deriveGlance({
        bots: board.bots,
        sessions: board.sessions,
        asks: asks.rows,
        asksReady: asks.enabled,
        avatarFor,
        nameFor,
      }),
    [asks.enabled, asks.rows, avatarFor, board.bots, board.sessions, nameFor],
  );

  const boardVm = React.useMemo(
    () =>
      deriveBoard({
        bots: board.bots,
        sessions: board.sessions,
        asks: asks.rows,
        avatarFor,
        nameFor,
      }),
    [asks.rows, avatarFor, board.bots, board.sessions, nameFor],
  );

  const keepOpenForList =
    openBotHandle !== null && board.bots.some((bot) => bot.handle === openBotHandle);
  const visible = board.enabled && ((glanceVm.visible && boardVm.visible) || keepOpenForList);

  // Never strand the Inbox hidden if the board feed turns off or empties while open.
  React.useEffect(() => {
    if (open && !visible && !board.loading) {
      onOpenChange(false);
    }
  }, [board.loading, onOpenChange, open, visible]);

  const handleOpenChange = React.useCallback(
    (nextOpen: boolean) => {
      setOpenBotHandle(null);
      lastAsksTriggerRef.current = null;
      onOpenChange(nextOpen);
    },
    [onOpenChange],
  );

  const handleOpenList = React.useCallback(
    (botHandle: string | null, triggerEl?: HTMLButtonElement | null) => {
      lastAsksTriggerRef.current = triggerEl ?? null;
      setOpenBotHandle(botHandle);
    },
    [],
  );

  const navigateAuthorized = React.useCallback(
    (target: string) => {
      const authorization = unsavedChanges
        ? unsavedChanges.authorizeRouteAction()
        : { runNavigation: (go: () => void) => go() };
      if (!authorization) return;
      setOpenBotHandle(null);
      lastAsksTriggerRef.current = null;
      // Consume the board's extra Inbox history entry when navigating away to a chat so
      // pressing Back from that chat returns directly to closed Inbox with no duplicate entry.
      authorization.runNavigation(() =>
        navigate(target, onBoardHistoryEntry ? { replace: true } : undefined),
      );
    },
    [navigate, onBoardHistoryEntry, unsavedChanges],
  );

  const handleOpenAsk = React.useCallback(
    (ask: GlanceAskItem) => {
      if (ask.kind === 'envelope') {
        const target = asks.openRow(ask.envelope);
        navigateAuthorized(target);
      }
    },
    [asks, navigateAuthorized],
  );

  const handleOpenSession = React.useCallback(
    (sessionId: string) => {
      navigateAuthorized(`/chat/${encodeURIComponent(sessionId)}`);
    },
    [navigateAuthorized],
  );

  const restoreSheetTriggerFocus = React.useCallback((botHandle: string, event: Event) => {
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
    ).find((el) => el.dataset.boardAsks === botHandle && !el.closest('[inert]'));
    const fallback =
      fallbackTrigger ??
      boardLayer?.querySelector<HTMLElement>('[data-live-handle="open"]') ??
      boardLayer?.querySelector<HTMLElement>('[data-live-title]');
    fallback?.focus({ preventScroll: true });
  }, []);

  const renderAsksTrigger = React.useCallback(
    (botHandle: string, trigger: React.ReactElement, options?: LiveAsksTriggerOptions) => {
      const useSheet = options?.sheet === true;
      return (
        <AsksListPopover
          open={openBotHandle === botHandle}
          onOpenChange={(nextOpen) => setOpenBotHandle(nextOpen ? botHandle : null)}
          botHandle={botHandle}
          enabled
          phone={useSheet ? true : undefined}
          asksState={asks}
          align="end"
          onCloseAutoFocus={
            useSheet ? (event) => restoreSheetTriggerFocus(botHandle, event) : undefined
          }
          replaceNavigation={onBoardHistoryEntry}
          trigger={trigger}
        />
      );
    },
    [asks, openBotHandle, restoreSheetTriggerFocus],
  );

  return (
    <>
      <LivePageHistorySync
        open={open && visible}
        onOpenChange={handleOpenChange}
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
          openListBotHandle={openBotHandle}
          renderAsksTrigger={asks.enabled ? renderAsksTrigger : undefined}
          manageHistory={false}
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
