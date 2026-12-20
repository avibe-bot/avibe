// Page-level mount for 现场's closed summary (`Glance`, form 新 1) at the top of `InboxPage`.
// Completely inert when `session-whiteboard` is off (zero requests, zero hooks beyond the auth check,
// unchanged Inbox DOM). When on, treats a missing board route (404) as "no summary shown".
import { memo, useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';

import { useBots } from '@/context/BotsContext';
import {
  createBoardReplyLocationState,
  deriveGlance,
  useAsks,
  useBoard,
  useWhiteboardEnabled,
  type GlanceAskItem,
  type GlanceLane,
} from '@/lib/board';
import { useIsMobile } from '@/lib/useIsMobile';

import { AsksListPopover } from './AsksListContainer';
import { Glance } from './Glance';

export interface GlanceMountProps {
  /** Override `useWhiteboardEnabled()` (for tests and isolated captures). */
  enabled?: boolean;
  /** Override phone layout detection (defaults to `useIsMobile()`). */
  phone?: boolean;
  /** Render working dots still at full opacity (for static captures). */
  still?: boolean;
  /** Optional board expansion hook (PR C). No handle renders when omitted. */
  onExpand?: () => void;
  className?: string;
}

function GlanceMountActive({
  phone: phoneOverride,
  still = false,
  onExpand,
  className,
}: Omit<GlanceMountProps, 'enabled'>) {
  const isMobile = useIsMobile();
  const phone = phoneOverride ?? isMobile;
  const navigate = useNavigate();
  const { botForHandle, displayName } = useBots();
  const board = useBoard({ enabled: true });
  const asks = useAsks({ enabled: true });
  const [openBotHandle, setOpenBotHandle] = useState<string | null>(null);

  const viewModel = useMemo(
    () =>
      deriveGlance({
        bots: board.bots,
        sessions: board.sessions,
        asks: asks.rows,
        asksReady: asks.enabled,
        avatarFor: (handle) => botForHandle(handle)?.avatar ?? null,
        nameFor: (handle, fallback) => {
          const found = botForHandle(handle);
          return found ? displayName(found) : fallback;
        },
      }),
    [asks.enabled, asks.rows, board.bots, board.sessions, botForHandle, displayName],
  );

  const handleOpenAsk = useCallback(
    (ask: GlanceAskItem) => {
      if (ask.kind === 'envelope') {
        const target = asks.openRow(ask.envelope);
        const state = createBoardReplyLocationState(ask.envelope);
        setOpenBotHandle(null);
        navigate(target, state ? { state } : undefined);
      }
    },
    [asks, navigate],
  );

  const renderTail = useCallback(
    (lane: GlanceLane, trigger: React.ReactElement) => {
      if (lane.handle === null) return trigger;
      return (
        <AsksListPopover
          open={openBotHandle === lane.handle}
          onOpenChange={(nextOpen) => setOpenBotHandle(nextOpen ? lane.handle : null)}
          botHandle={lane.handle}
          enabled
          asksState={asks}
          align="end"
          trigger={trigger}
        />
      );
    },
    [asks, openBotHandle],
  );

  const keepOpenForList =
    openBotHandle !== null && board.bots.some((bot) => bot.handle === openBotHandle);

  // Wait until both `/api/board` and `/api/inbox/envelopes` settle before showing the sheet so it
  // mounts once at its final height instead of popping in and growing a second time.
  if (!board.enabled || board.loading || (asks.loading && !keepOpenForList)) return null;
  if (!viewModel.visible && !keepOpenForList) return null;

  return (
    <Glance
      lanes={viewModel.lanes}
      allClear={viewModel.allClear}
      phone={phone}
      still={still}
      onOpenAsk={handleOpenAsk}
      openListBotHandle={openBotHandle}
      renderTail={asks.enabled ? renderTail : undefined}
      onExpand={onExpand}
      className={className}
    />
  );
}

/**
 * Mounts 现场's closed summary at the top of the Inbox when `session-whiteboard` is enabled.
 * Renders nothing and makes zero requests when `session-whiteboard` is off.
 */
export const GlanceMount = memo(function GlanceMount({
  enabled,
  phone,
  still,
  onExpand,
  className,
}: GlanceMountProps) {
  const whiteboardEnabled = useWhiteboardEnabled();
  const active = enabled ?? whiteboardEnabled;
  if (!active) return null;
  return (
    <GlanceMountActive
      phone={phone}
      still={still}
      onExpand={onExpand}
      className={className}
    />
  );
});
