// Fetches a partner's card (`GET /api/bots/<handle>/card`, which owns `directory` and fresh
// `rooms`) and instance config (`GET /api/config`, which says whether any runnable IM platform
// is connected), guarding against all four stale/disagreement faults:
//   1. Retry failure never wipes the last known good directory, rooms, or platform state.
//   2. Unknown / failed first load never draws "没有" or "还没有接入聊天应用".
//   3. Late answers for a partner the user has left are dropped and never paint onto the next one.
//   4. Roster `rooms` (`useBots()`) and card `rooms` (`getBotCard`) reconcile by `nextBotActivityReadOrder()`.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { isAppAllowedForCapabilities } from '@/apps/useVisibleBuiltinApps';
import { useApi } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { nextBotActivityReadOrder, type BotRooms } from '@/lib/bots';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';

import {
  hasConnectedGroupImPlatform,
  hasConnectedImPlatform,
  resolveNewerPartnerRooms,
  resolvePartnerChatAppsModel,
  resolvePartnerMemoryFolderModel,
  type PartnerChatAppsModel,
  type PartnerMemoryFolderModel,
} from './partnerSettingsModel';

type CardSnapshot = {
  handle: string;
  directory: string | null | undefined;
  directoryOmitted: boolean;
  rooms: BotRooms | null | undefined;
  roomsOmitted: boolean;
  readOrder: number;
  settled: boolean;
};

type ConfigSnapshot = {
  hasConnectedPlatform: boolean | null;
  hasConnectedGroupPlatform: boolean;
  settled: boolean;
};

export function usePartnerSettingsMeta(handle: string | null): {
  memoryFolder: PartnerMemoryFolderModel;
  chatApps: PartnerChatAppsModel;
} {
  const { t } = useTranslation();
  const api = useApi();
  const bots = useBots();
  const { capabilities } = useInstanceAuthorization();
  const surfaceActive = useRouteSurfaceActive();

  const isOwner = capabilities.is_instance_owner === true;
  const canOpenFiles = isAppAllowedForCapabilities('files', capabilities);
  const canManagePlatforms = capabilities.can_manage_instance === true;
  // Server returns `directory` only to the owner and `rooms` only to instance managers
  // (vibe/ui_bot_card.py). Anyone else sees neither row and fires neither read.
  const canReadCard = Boolean(handle && (isOwner || canManagePlatforms));
  const hasGetBotCard = typeof api.getBotCard === 'function';
  const hasGetConfig = typeof api.getConfig === 'function';
  const bot = handle ? bots.botForHandle(handle) : undefined;
  const rosterRooms = bot?.rooms;
  const rosterReadOrder = bots.rosterReadOrder ?? 0;

  const [cardState, setCardState] = useState<CardSnapshot | null>(null);
  const [configState, setConfigState] = useState<ConfigSnapshot>({
    hasConnectedPlatform: null,
    hasConnectedGroupPlatform: true,
    settled: false,
  });

  const activeHandleRef = useRef(handle);
  const cardSeqRef = useRef(0);
  const configSeqRef = useRef(0);

  useEffect(() => {
    activeHandleRef.current = handle;
  }, [handle]);

  // Read `GET /api/bots/<handle>/card` on mount, handle switch, and surface return —
  // NOT on every roster refresh (a newer roster already wins for `rooms` via read order,
  // and `directory` does not change).
  useEffect(() => {
    if (!canReadCard || !handle || !surfaceActive || !hasGetBotCard) return;
    const targetHandle = handle;
    const seq = ++cardSeqRef.current;
    const readOrder = nextBotActivityReadOrder();
    let live = true;
    api.getBotCard(targetHandle, { cache: false, handleError: false }).then(
      (card) => {
        if (!live || seq !== cardSeqRef.current || activeHandleRef.current !== targetHandle) return;
        const hasDirectory = Object.prototype.hasOwnProperty.call(card, 'directory');
        const hasRooms = Object.prototype.hasOwnProperty.call(card, 'rooms');
        setCardState((prev) => {
          const same = prev?.handle === targetHandle ? prev : null;
          return {
            handle: targetHandle,
            directory: hasDirectory ? (card.directory ?? null) : same?.directory,
            directoryOmitted: !hasDirectory,
            rooms: hasRooms ? (card.rooms ?? null) : same?.rooms,
            roomsOmitted: !hasRooms,
            readOrder,
            settled: true,
          };
        });
      },
      () => {
        if (!live || seq !== cardSeqRef.current || activeHandleRef.current !== targetHandle) return;
        // Preserve any previously known good values for this same handle on retry failure.
        setCardState((prev) =>
          prev && prev.handle === targetHandle
            ? { ...prev, settled: true }
            : {
                handle: targetHandle,
                directory: undefined,
                directoryOmitted: false,
                rooms: undefined,
                roomsOmitted: false,
                readOrder: 0,
                settled: true,
              },
        );
      },
    );
    return () => {
      live = false;
    };
  }, [api, canReadCard, handle, hasGetBotCard, surfaceActive]);

  // Read `GET /api/config` on mount, handle switch, and surface return so we know whether
  // any runnable IM platform is connected before showing bound rooms or "没有".
  useEffect(() => {
    if (!canManagePlatforms || !handle || !surfaceActive || !hasGetConfig) return;
    const seq = ++configSeqRef.current;
    let live = true;
    api.getConfig().then(
      (cfg) => {
        if (!live || seq !== configSeqRef.current) return;
        setConfigState({
          hasConnectedPlatform: hasConnectedImPlatform(cfg),
          hasConnectedGroupPlatform: hasConnectedGroupImPlatform(cfg),
          settled: true,
        });
      },
      () => {
        if (!live || seq !== configSeqRef.current) return;
        // Preserve last known good connected-platform answer on retry failure.
        setConfigState((prev) => ({ ...prev, settled: true }));
      },
    );
    return () => {
      live = false;
    };
  }, [api, canManagePlatforms, handle, hasGetConfig, surfaceActive]);

  if (!handle) {
    return {
      memoryFolder: { kind: 'hidden' },
      chatApps: { kind: 'hidden' },
    };
  }

  const activeCard = cardState?.handle === handle ? cardState : null;
  const cardLoading = hasGetBotCard && !activeCard?.settled;
  const configLoading = hasGetConfig && !configState.settled;
  const rooms = resolveNewerPartnerRooms(
    rosterRooms,
    rosterReadOrder,
    activeCard?.rooms,
    activeCard?.readOrder ?? 0,
  );

  // `directory` is owner-only on the server: hide at once for non-owners (no shimmer or error).
  const memoryFolder = resolvePartnerMemoryFolderModel(t, {
    directory: isOwner ? activeCard?.directory : null,
    directoryOmitted: !isOwner || !hasGetBotCard || (activeCard?.directoryOmitted ?? false),
    cardLoading,
    canOpenFiles,
  });

  const chatApps = resolvePartnerChatAppsModel(t, {
    handle,
    rooms,
    roomsOmitted: !canManagePlatforms && (activeCard?.roomsOmitted ?? rosterRooms === undefined),
    hasConnectedPlatform: configState.hasConnectedPlatform,
    hasConnectedGroupPlatform: configState.hasConnectedGroupPlatform,
    cardLoading,
    configLoading,
    canManagePlatforms,
  });

  return { memoryFolder, chatApps };
}
