import { Trans, useTranslation } from 'react-i18next';
import { Check } from 'lucide-react';
import clsx from 'clsx';

import { useBots } from '../../../context/BotsContext';
import { useWorkbenchInbox } from '../../../context/WorkbenchInboxContext';
import { botRole, type Bot } from '@/lib/bots';
import { formatRowSummary } from '@/lib/conversationRowSummary';
import { formatRelativeTime } from '@/lib/relativeTime';
import { BotFace } from './BotFace';

/** One Bot in a list of Bots (ui/design: mobile/bot-conversation/switch,
 *  home/main-bot-unavailable/switch-invalid-phone): its face, with unread and
 *  running; its name; what it is doing or last said; and when. A list that follows the previews
 *  keeps the Inbox feed on while it is open (`useWorkbenchInbox()`); the row only reads it. */
export function BotSwitchRow({
  bot,
  selected = false,
  disabled = false,
  onPick,
}: {
  bot: Bot;
  selected?: boolean;
  disabled?: boolean;
  onPick: () => void;
}) {
  const { t } = useTranslation();
  const { displayName, statusBySession } = useBots();
  const { inboxSessions, unreadBySession } = useWorkbenchInbox({ feed: false });
  const name = displayName(bot);
  // The main Bot's stored role is written for Agents; a row shows its UI copy.
  const role = botRole(bot, t('bots.mainRole'));
  const row = inboxSessions.find((session) => session.session_id === bot.session_id);
  const running = !disabled && statusBySession[bot.session_id] === 'running';
  const unread = disabled ? 0 : (unreadBySession[bot.session_id] ?? 0);
  const said = disabled ? t('workbench.home.mainBotUnavailable') : (formatRowSummary(row?.summary, t) || role);
  return (
    <button
      type="button"
      disabled={disabled}
      aria-current={selected && !disabled ? 'page' : undefined}
      onClick={disabled ? undefined : onPick}
      className={clsx(
        'flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition',
        // The open Bot: its avatar's edge lit (the shared selected look) on a soft row.
        disabled
          ? 'cursor-not-allowed'
          : selected
            ? 'bg-mint-soft'
            : 'hover:bg-foreground/3',
      )}
    >
      <span className={clsx('shrink-0', disabled && 'opacity-50')}>
        <BotFace avatar={bot.avatar} name={name} size={44} unread={unread} running={running} inList selected={selected && !disabled} dotWell={selected && !disabled ? 'bg-mint-soft' : 'bg-surface'} />
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex items-center gap-1.5">
          <span className={clsx('truncate text-base font-semibold text-foreground', disabled && 'opacity-50')}>{name}</span>
          {bot.builtin && (
            <span className="shrink-0 rounded bg-mint-soft px-1 text-3xs font-semibold leading-3.5 text-mint-ink">
              {t('bots.mainBadge')}
            </span>
          )}
        </span>
        <span className={clsx('text-xs', disabled ? 'leading-snug text-muted' : clsx('truncate', unread > 0 ? 'text-foreground' : 'text-muted'))}>
          {running ? (
            <Trans
              i18nKey="bots.runningPreview"
              values={{ preview: said }}
              components={{ running: <span className="font-semibold text-mint-ink" /> }}
            />
          ) : said}
        </span>
      </span>
      <span className="flex shrink-0 flex-col items-end gap-1">
        {!disabled && row && <span className="font-mono text-2xs text-muted">{formatRelativeTime(row.last_activity_at, t)}</span>}
        {selected && !disabled && <Check className="size-4 text-mint-ink" />}
      </span>
    </button>
  );
}
