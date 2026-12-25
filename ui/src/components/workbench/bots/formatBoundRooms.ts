// Shared formatter for bound IM rooms (「2 个群和 1 个私聊」 / one half alone / empty).
// Kept separate from partnerSettingsModel.ts so RemoveBotDialog (sidebar/projects)
// does not pull agents-only bots.settings.* copy into the first-screen bundle.
import type { TFunction } from 'i18next';

import type { BotRooms } from '@/lib/bots';

export function formatBoundRooms(t: TFunction, { groups, direct }: BotRooms): string {
  const inGroups = groups > 0 ? t('bots.removeConfirm.stops.groups', { count: groups }) : '';
  const inDirect = direct > 0 ? t('bots.removeConfirm.stops.direct', { count: direct }) : '';
  if (inGroups && inDirect) {
    return t('bots.removeConfirm.stops.groupsAndDirect', { groups: inGroups, direct: inDirect });
  }
  return inGroups || inDirect;
}
