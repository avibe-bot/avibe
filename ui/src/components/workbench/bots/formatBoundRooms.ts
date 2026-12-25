// Shared formatter for bound IM rooms (and optional topics in RemoveBotDialog):
// 「2 个群和 1 个私聊」 / 「2 个群、1 个私聊和 3 个话题」 / single item / empty.
// Kept separate from partnerSettingsModel.ts so RemoveBotDialog (sidebar/projects)
// does not pull agents-only bots.settings.* copy into the first-screen bundle.
import type { TFunction } from 'i18next';

import type { BotRooms } from '@/lib/bots';

export function formatBoundRooms(
  t: TFunction,
  { groups, direct, topics = 0 }: BotRooms & { topics?: number },
): string {
  const rooms = [
    groups > 0 ? t('bots.removeConfirm.stops.groups', { count: groups }) : '',
    direct > 0 ? t('bots.removeConfirm.stops.direct', { count: direct }) : '',
    topics > 0 ? t('bots.removeConfirm.stops.topics', { count: topics }) : '',
  ].filter(Boolean);
  return rooms.slice(1).reduce(
    (first, second, index) =>
      t(index === rooms.length - 2 ? 'bots.removeConfirm.stops.and' : 'bots.removeConfirm.stops.comma', {
        first,
        second,
      }),
    rooms[0] ?? '',
  );
}
