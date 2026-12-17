import clsx from 'clsx';
import React from 'react';
import { useTranslation } from 'react-i18next';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { useBots } from '@/context/BotsContext';

/** Collapsed card route summary for a room or DM user bound to a Bot. */
export const BotRouteMeta: React.FC<{
  handle: string;
  available?: boolean;
  className?: string;
}> = ({ handle, available, className }) => {
  const { t } = useTranslation();
  const { botForHandle, displayName, listed } = useBots();
  const bot = botForHandle(handle);
  const name = bot ? displayName(bot) : handle;
  const unavailable = available === false || (listed && !bot);

  return (
    <span className={clsx('inline-flex min-w-0 max-w-[60%] shrink-0 items-center gap-1.5', className)}>
      <BotAvatar avatar={bot?.avatar ?? null} name={name} size={14} />
      <span className={clsx('truncate', unavailable && 'text-gold-ink')}>
        {unavailable ? t('channelList.botRouteArchivedMeta', { name }) : name}
      </span>
    </span>
  );
};
