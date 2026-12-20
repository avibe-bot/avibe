// Page-level mount for 现场's closed summary (`Glance`, form 新 1) at the top of `InboxPage`.
// Completely inert when `session-whiteboard` is off (zero requests, zero hooks beyond the auth check,
// unchanged Inbox DOM). When on, treats a missing board route (404) as "no summary shown".
import { memo, useCallback, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { useBots } from '@/context/BotsContext';
import {
  OTHER_SESSIONS_LANE_KEY,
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
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const phone = phoneOverride ?? isMobile;
  const navigate = useNavigate();
  const { botForHandle, displayName } = useBots();
  const board = useBoard({ enabled: true });
  const asks = useAsks({ enabled: true });
  const [openLaneKey, setOpenLaneKey] = useState<string | null>(null);

  const keepOtherLane =
    openLaneKey === OTHER_SESSIONS_LANE_KEY &&
    asks.lastDismissed !== null &&
    (asks.lastDismissed.lane_bot_handle ?? asks.lastDismissed.bot_handle) === null;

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
        otherName: t('live.asks.others'),
        keepOtherLane,
      }),
    [asks.enabled, asks.rows, board.bots, board.sessions, botForHandle, displayName, keepOtherLane, t],
  );

  const handleOpenAsk = useCallback(
    (ask: GlanceAskItem) => {
      if (ask.kind === 'envelope') {
        const target = asks.openRow(ask.envelope);
        const state = createBoardReplyLocationState(ask.envelope);
        setOpenLaneKey(null);
        navigate(target, state ? { state } : undefined);
      }
    },
    [asks, navigate],
  );

  const renderTail = useCallback(
    (lane: GlanceLane, trigger: React.ReactElement) => {
      const laneKey = lane.id;
      return (
        <AsksListPopover
          open={openLaneKey === laneKey}
          onOpenChange={(nextOpen) => setOpenLaneKey(nextOpen ? laneKey : null)}
          botHandle={lane.handle}
          enabled
          asksState={asks}
          align="end"
          trigger={trigger}
        />
      );
    },
    [asks, openLaneKey],
  );

  const keepOpenForList =
    openLaneKey !== null &&
    (openLaneKey === OTHER_SESSIONS_LANE_KEY
      ? viewModel.lanes.some((lane) => lane.id === OTHER_SESSIONS_LANE_KEY)
      : board.bots.some((bot) => bot.handle === openLaneKey));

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
      openListBotHandle={openLaneKey}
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
