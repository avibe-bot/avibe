import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useInRouterContext } from 'react-router-dom';

import { cn } from '../../lib/utils';
import { badgeVariants, inlineBadgeTriggerClassName, inlineMentionChipClassName } from './badge-variants';

export type AgentMentionChipProps = {
  name: string;
  fallback?: ReactNode;
  /** When true, clicking/tapping opens this Agent on the Agents page
   *  (`/agents?tab=definitions&agent=<name>`). Set false inside non-interactive
   *  previews or for an Agent that no longer exists. */
  interactive?: boolean;
  className?: string;
};

/** An `@<agent:name>` mention as a chip opening that Agent on the Agents page
 *  on click/tap. Shares hover, focus ring, keyboard, and screen-reader
 *  behaviour with `SessionMentionChip` and `BotMentionChip`. */
export const AgentMentionChip: React.FC<AgentMentionChipProps> = ({
  name,
  fallback,
  interactive = true,
  className,
}) => {
  const { t } = useTranslation();
  const inRouter = useInRouterContext();
  const trimmed = name.trim();
  const canOpen = interactive && Boolean(trimmed);
  const tooltip = trimmed || undefined;
  const translated = trimmed ? t('bots.mentionName', { name: trimmed }) : null;
  const displayNode =
    fallback ?? (translated && translated !== 'bots.mentionName' ? translated : trimmed);

  const chipClassName = cn(
    badgeVariants({ variant: 'success' }),
    inlineMentionChipClassName,
    canOpen && inlineBadgeTriggerClassName,
    canOpen && 'hover:bg-mint/20 focus-visible:ring-2 focus-visible:ring-ring',
    className,
  );

  const inner = <span className="min-w-0 truncate">{displayNode}</span>;

  if (!canOpen) {
    return (
      <span className={chipClassName} title={tooltip} data-agent-mention={name}>
        {inner}
      </span>
    );
  }

  const href = `/agents?tab=definitions&agent=${encodeURIComponent(trimmed)}`;
  if (inRouter) {
    return (
      <Link to={href} className={chipClassName} title={tooltip} data-agent-mention={name}>
        {inner}
      </Link>
    );
  }

  return (
    <a href={href} className={chipClassName} title={tooltip} data-agent-mention={name}>
      {inner}
    </a>
  );
};
