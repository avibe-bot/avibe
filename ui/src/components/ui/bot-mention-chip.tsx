import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useInRouterContext } from 'react-router-dom';

import { useBots } from '../../context/BotsContext';
import { botSessionPath } from '../../lib/bots';
import { cn } from '../../lib/utils';
import { BotAvatar } from './bot-avatar';
import { badgeVariants, inlineBadgeTriggerClassName, inlineMentionChipClassName } from './badge-variants';

export type BotMentionChipProps = {
  handle: string;
  fallback: ReactNode;
  /** When true, clicking/tapping opens the Bot's conversation (`/chat/<sessionId>`).
   *  Set false inside non-interactive previews; a missing Bot always stays a
   *  plain chip. */
  interactive?: boolean;
  className?: string;
};

/** A `@<bot:handle>` mention as a chip: the Bot's avatar and its current display
 *  name (D3), opening that Bot's conversation on click/tap. Off the Owner's
 *  surfaces, or for a Bot since removed, it keeps the label the message was
 *  sent with as a plain chip. */
export const BotMentionChip: React.FC<BotMentionChipProps> = ({
  handle,
  fallback,
  interactive = true,
  className,
}) => {
  const { t } = useTranslation();
  const inRouter = useInRouterContext();
  const { botForHandle, mainBotUnavailable, displayName } = useBots();
  const bot = botForHandle(handle);
  const unavailable = Boolean(bot?.builtin && mainBotUnavailable);
  const canOpen = interactive && Boolean(bot) && !unavailable;
  const name = bot ? displayName(bot) : null;
  const tooltip = name ?? undefined;
  const translated = name !== null ? t('bots.mentionName', { name }) : null;
  const botLabel = translated && translated !== 'bots.mentionName' ? translated : fallback;

  const chipClassName = cn(
    badgeVariants({ variant: 'success' }),
    inlineMentionChipClassName,
    'gap-1',
    bot && 'pl-0.5',
    canOpen && inlineBadgeTriggerClassName,
    canOpen && 'hover:bg-mint/20 focus-visible:ring-2 focus-visible:ring-ring',
    className,
  );

  const inner = bot ? (
    <>
      <BotAvatar avatar={bot.avatar} name={name!} size={14} />
      <span className="min-w-0 truncate">{botLabel}</span>
    </>
  ) : (
    <span className="min-w-0 truncate">{fallback}</span>
  );

  if (!canOpen || !bot) {
    return (
      <span className={chipClassName} title={tooltip} data-bot-mention={handle}>
        {inner}
      </span>
    );
  }

  const href = botSessionPath(bot);
  if (inRouter) {
    return (
      <Link to={href} className={chipClassName} title={tooltip} data-bot-mention={handle}>
        {inner}
      </Link>
    );
  }

  return (
    <a href={href} className={chipClassName} title={tooltip} data-bot-mention={handle}>
      {inner}
    </a>
  );
};
