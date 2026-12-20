// Dual-layout container for 现场 (ui/design: board/board-shipped/*; plan §4.2, §4.3, §6, §7).
// Mounts BOTH the closed summary (`Glance`) and the opened four-column board (`Board` / `BoardPhone`)
// at once and switches between them via an explicit `open: boolean` (instant, no animation).
// Both layouts remain DOM-measurable (`visibility: hidden`, never `display: none`) with stable
// `data-live-bot`, `data-live-session`, and `data-live-count` attributes so PR C2 can drive the
// flight transition between them without restructuring the tree.
import * as React from 'react';
import clsx from 'clsx';
import { useNavigate } from 'react-router-dom';

import { useBots } from '@/context/BotsContext';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import {
  DEFAULT_QUIET_FOLD,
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
import { useIsMobile } from '@/lib/useIsMobile';
import { useMinute } from '@/lib/useMinute';

import { AsksListPopover } from './AsksListContainer';
import { Board, BoardPhone, HandlePill, PageTitle } from './Board';
import { Glance } from './Glance';

export interface LivePageProps {
  glance: GlanceViewModel;
  board: BoardViewModel;
  /** False shows `Glance`; true shows `Board` (desktop) or full-screen `BoardPhone` (phone). */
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
  /** Quiet-column card cap per lane on desktop (default 5). */
  fold?: number;
  selectedSessionId?: string;
  onOpenAsk?: (ask: GlanceAskItem) => void;
  onOpenSession?: (sessionId: string) => void;
  onOpenList?: (botHandle: string | null) => void;
  openListBotHandle?: string | null;
  renderAsksTrigger?: (botHandle: string, trigger: React.ReactElement) => React.ReactNode;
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
  fold = DEFAULT_QUIET_FOLD,
  selectedSessionId,
  onOpenAsk,
  onOpenSession,
  onOpenList,
  openListBotHandle = null,
  renderAsksTrigger,
  className,
}: LivePageProps) {
  const renderGlanceTail = React.useCallback(
    (lane: GlanceLane, trigger: React.ReactElement) =>
      renderAsksTrigger && lane.handle !== null ? renderAsksTrigger(lane.handle, trigger) : trigger,
    [renderAsksTrigger],
  );

  const renderBoardAsks = React.useCallback(
    (lane: BoardLane, trigger: React.ReactElement) =>
      renderAsksTrigger && lane.bot !== null ? renderAsksTrigger(lane.bot, trigger) : trigger,
    [renderAsksTrigger],
  );

  const handleExpand = React.useCallback(() => onOpenChange(true), [onOpenChange]);
  const handleCollapse = React.useCallback(() => onOpenChange(false), [onOpenChange]);

  return (
    <div
      data-live-page=""
      data-state={open ? 'open' : 'closed'}
      className={clsx('relative w-full', open && !phone && 'h-full', className)}
    >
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

      {/* Layer B: Opened four-column board (`BoardPhone` full-screen on phone, `Board` full-page on desktop). */}
      {phone ? (
        <div
          data-live-layer="board"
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
            openListBotHandle={open ? openListBotHandle : null}
            renderAsks={open && renderAsksTrigger ? renderBoardAsks : undefined}
            onCollapse={handleCollapse}
          />
        </div>
      ) : (
        <div
          data-live-layer="board"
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
              renderAsks={open && renderAsksTrigger ? renderBoardAsks : undefined}
            />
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
  const navigate = useNavigate();
  const unsavedChanges = React.useContext(UnsavedChangesContext);
  const { botForHandle, displayName } = useBots();
  const board = useBoard({ enabled: true });
  const asks = useAsks({ enabled: true });
  const minute = useMinute();
  const [openBotHandle, setOpenBotHandle] = React.useState<string | null>(null);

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
      onOpenChange(nextOpen);
    },
    [onOpenChange],
  );

  const navigateAuthorized = React.useCallback(
    (target: string) => {
      const authorization = unsavedChanges
        ? unsavedChanges.authorizeRouteAction()
        : { runNavigation: (go: () => void) => go() };
      if (!authorization) return;
      setOpenBotHandle(null);
      authorization.runNavigation(() => navigate(target));
    },
    [navigate, unsavedChanges],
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

  const renderAsksTrigger = React.useCallback(
    (botHandle: string, trigger: React.ReactElement) => (
      <AsksListPopover
        open={openBotHandle === botHandle}
        onOpenChange={(nextOpen) => setOpenBotHandle(nextOpen ? botHandle : null)}
        botHandle={botHandle}
        enabled
        asksState={asks}
        align="end"
        trigger={trigger}
      />
    ),
    [asks, openBotHandle],
  );

  if (!visible) return null;

  return (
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
      openListBotHandle={openBotHandle}
      renderAsksTrigger={asks.enabled ? renderAsksTrigger : undefined}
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
