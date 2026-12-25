// Fetches a partner's card (`GET /api/bots/<handle>/card`, which owns `directory` and fresh
// `rooms`) and instance config (`GET /api/config`, which says whether any IM platform is enabled),
// guarding against all four stale/disagreement faults:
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

  const canOpenFiles = isAppAllowedForCapabilities('files', capabilities);
  const canManagePlatforms = capabilities.can_manage_instance === true;
  const canReadCard = Boolean(handle && (capabilities.can_read_instance === true || capabilities.is_instance_owner === true));
  const hasGetBotCard = typeof api.getBotCard === 'function';
  const hasGetConfig = typeof api.getConfig === 'function';
  const bot = handle ? bots.botForHandle(handle) : undefined;
  const rosterRooms = bot?.rooms;
  const rosterReadOrder = bots.rosterReadOrder ?? 0;

  const [cardState, setCardState] = useState<CardSnapshot | null>(null);
  const [configState, setConfigState] = useState<ConfigSnapshot>({
    hasConnectedPlatform: null,
    settled: false,
  });

  const activeHandleRef = useRef(handle);
  const cardSeqRef = useRef(0);
  const configSeqRef = useRef(0);

  useEffect(() => {
    activeHandleRef.current = handle;
  }, [handle]);

  // Read `GET /api/bots/<handle>/card` on mount, handle switch, roster refresh, and surface return.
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
  }, [api, canReadCard, handle, hasGetBotCard, rosterReadOrder, surfaceActive]);

  // Read `GET /api/config` so zero bound rooms can distinguish "none connected" from "none bound".
  useEffect(() => {
    if (!canReadCard || !handle || !surfaceActive || !hasGetConfig) return;
    const seq = ++configSeqRef.current;
    let live = true;
    api.getConfig().then(
      (cfg) => {
        if (!live || seq !== configSeqRef.current) return;
        setConfigState({ hasConnectedPlatform: hasConnectedImPlatform(cfg), settled: true });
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
  }, [api, canReadCard, handle, hasGetConfig, rosterReadOrder, surfaceActive]);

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

  const memoryFolder = resolvePartnerMemoryFolderModel(t, {
    directory: activeCard?.directory,
    directoryOmitted: !hasGetBotCard || (activeCard?.directoryOmitted ?? false),
    cardLoading,
    canOpenFiles,
  });

  const chatApps = resolvePartnerChatAppsModel(t, {
    handle,
    rooms,
    roomsOmitted: activeCard?.roomsOmitted ?? (!canManagePlatforms && rosterRooms === undefined),
    hasConnectedPlatform: configState.hasConnectedPlatform,
    cardLoading,
    configLoading,
    canManagePlatforms,
  });

  return { memoryFolder, chatApps };
}
