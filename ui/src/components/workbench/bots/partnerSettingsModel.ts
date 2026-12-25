// Pure view-model helpers for a partner's settings rows (记忆文件夹 and 聊天应用),
// shared with RemoveBotDialog and reconciling the two room-count sources by read order.
import type { TFunction } from 'i18next';

import type { BotRooms } from '@/lib/bots';
import { getEnabledPlatforms, getImPlatforms, isWorkbenchPlatform } from '@/lib/platforms';

/** Formats bound IM rooms using the shared Bot room copy: 「2 个群和 1 个私聊」,
 *  one half alone when the other is 0, or empty string when both are 0. */
export function formatBoundRooms(t: TFunction, { groups, direct }: BotRooms): string {
  const inGroups = groups > 0 ? t('bots.removeConfirm.stops.groups', { count: groups }) : '';
  const inDirect = direct > 0 ? t('bots.removeConfirm.stops.direct', { count: direct }) : '';
  if (inGroups && inDirect) {
    return t('bots.removeConfirm.stops.groupsAndDirect', { groups: inGroups, direct: inDirect });
  }
  return inGroups || inDirect;
}

/** Pick `rooms` from whichever read (`GET /api/bots` roster vs `GET /api/bots/<handle>/card`)
 *  was issued more recently (`nextBotActivityReadOrder`). Returns `null` when neither source
 *  carries `rooms` so unknown is never drawn as none. */
export function resolveNewerPartnerRooms(
  rosterRooms: BotRooms | null | undefined,
  rosterOrder: number,
  cardRooms: BotRooms | null | undefined,
  cardOrder: number,
): BotRooms | null {
  if (cardRooms != null && rosterRooms != null) {
    return cardOrder > rosterOrder ? cardRooms : rosterRooms;
  }
  return cardRooms ?? rosterRooms ?? null;
}

/** True when at least one real IM platform (excluding the in-process workbench) is enabled. */
export function hasConnectedImPlatform(config: unknown): boolean {
  const imIds = new Set(getImPlatforms(config).map((platform) => platform.id));
  const rawEnabled = (config as { platforms?: { enabled?: unknown } } | null)?.platforms?.enabled;
  if (Array.isArray(rawEnabled)) {
    return rawEnabled.some((id): id is string => typeof id === 'string' && !isWorkbenchPlatform(id) && imIds.has(id));
  }
  return getEnabledPlatforms(config).some((id) => !isWorkbenchPlatform(id) && imIds.has(id));
}

export type PartnerMemoryFolderModel =
  | { kind: 'hidden' }
  | { kind: 'loading' }
  | { kind: 'ready'; path: string; href: string | null }
  | { kind: 'unavailable'; text: string };

export function resolvePartnerMemoryFolderModel(
  t: TFunction,
  {
    directory,
    directoryOmitted = false,
    cardLoading,
    canOpenFiles,
  }: {
    /** Server-supplied directory path (`GET /api/bots/<handle>/card`), never assembled on the client. */
    directory: string | null | undefined;
    /** True when the card read succeeded without `directory` (e.g. non-owner). */
    directoryOmitted?: boolean;
    cardLoading: boolean;
    canOpenFiles: boolean;
  },
): PartnerMemoryFolderModel {
  if (typeof directory === 'string' && directory.trim() !== '') {
    return {
      kind: 'ready',
      path: directory,
      href: canOpenFiles ? `/apps/files?path=${encodeURIComponent(directory)}` : null,
    };
  }
  if (directoryOmitted) return { kind: 'hidden' };
  if (cardLoading) return { kind: 'loading' };
  return { kind: 'unavailable', text: t('bots.settings.readFailed') };
}

export type PartnerChatAppsModel =
  | { kind: 'hidden' }
  | { kind: 'loading' }
  | { kind: 'bound'; text: string; href: string | null }
  | { kind: 'none-connected'; text: string; href: string | null }
  | { kind: 'none-bound'; text: string; href: string | null }
  | { kind: 'unavailable'; text: string; href: string | null };

export function resolvePartnerChatAppsModel(
  t: TFunction,
  {
    handle,
    rooms,
    roomsOmitted = false,
    hasConnectedPlatform,
    cardLoading,
    configLoading,
    canManagePlatforms,
  }: {
    handle: string;
    rooms: BotRooms | null;
    /** True when the reader is not permitted to read rooms (e.g. viewer). */
    roomsOmitted?: boolean;
    /** `null` until `getConfig()` succeeds (or when it failed with no prior answer). */
    hasConnectedPlatform: boolean | null;
    cardLoading: boolean;
    configLoading: boolean;
    canManagePlatforms: boolean;
  },
): PartnerChatAppsModel {
  if (roomsOmitted && rooms === null) return { kind: 'hidden' };
  if (rooms !== null) {
    const bound = formatBoundRooms(t, rooms);
    if (bound) {
      const target = rooms.groups === 0 && rooms.direct > 0
        ? `/settings/platforms/users?bot=${encodeURIComponent(handle)}`
        : `/settings/platforms/groups?bot=${encodeURIComponent(handle)}`;
      return { kind: 'bound', text: bound, href: canManagePlatforms ? target : null };
    }
    // Zero bound rooms: distinguish "none connected" from "none bound" only once config answered.
    if (hasConnectedPlatform === false) {
      return {
        kind: 'none-connected',
        text: t('bots.settings.noChatAppsConnected'),
        href: canManagePlatforms ? '/settings/platforms' : null,
      };
    }
    if (hasConnectedPlatform === true) {
      return {
        kind: 'none-bound',
        text: t('bots.settings.noBoundRooms'),
        href: canManagePlatforms ? `/settings/platforms/groups?bot=${encodeURIComponent(handle)}` : null,
      };
    }
    if (configLoading) return { kind: 'loading' };
    return {
      kind: 'unavailable',
      text: t('bots.settings.readFailed'),
      href: null,
    };
  }
  if (cardLoading) return { kind: 'loading' };
  return {
    kind: 'unavailable',
    text: t('bots.settings.readFailed'),
    href: null,
  };
}
