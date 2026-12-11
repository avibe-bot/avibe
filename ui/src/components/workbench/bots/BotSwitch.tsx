import { useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { Check, ChevronDown, UserPlus } from 'lucide-react';
import clsx from 'clsx';

import { useBotOrderHold, useBots } from '../../../context/BotsContext';
import { useWorkbenchInbox } from '../../../context/WorkbenchInboxContext';
import { botRole, botSessionPath, type Bot } from '@/lib/bots';
import { messageExcerpt } from '@/lib/messageExcerpt';
import { formatRelativeTime } from '@/lib/relativeTime';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { BotAvatar } from '../../ui/bot-avatar';
import { Button } from '../../ui/button';
import { Dialog, DialogContent, DialogTitle } from '../../ui/dialog';
import { BotFace } from './BotFace';

const countLabel = (count: number) => (count > 99 ? '99+' : String(count));

// A Bot conversation's title (docs/plans/bots.md D5): the Bot's avatar and name. On a
// phone it is also the way to the other Bots (ui/design: mobile/bot-conversation/header):
// a tap opens every Bot in a sheet (mobile/bot-conversation/switch), and a cyan count
// on the chevron says the others have unread replies. A desktop has the sidebar's strip
// for that, so there the title stays a title.
export function BotConversationTitle({ bot }: { bot: Bot }) {
  const { t } = useTranslation();
  const isDesktop = useIsDesktop();
  const [open, setOpen] = useState(false);
  const { bots, mainBotUnavailable, displayName, statusBySession } = useBots();
  const { unreadBySession } = useWorkbenchInbox({ feed: false });
  const name = displayName(bot);
  if (isDesktop) {
    return (
      <div className="flex min-w-0 items-center gap-2">
        <BotAvatar avatar={bot.avatar} name={name} size={26} />
        <span className="min-w-0 truncate text-base font-bold text-foreground">{name}</span>
      </div>
    );
  }
  const othersUnread = bots
    .filter((each) => each.handle !== bot.handle && !(each.builtin && mainBotUnavailable))
    .reduce((sum, each) => sum + (unreadBySession[each.session_id] ?? 0), 0);
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={t('bots.switchBot', { name })}
        className={clsx(
          '-ml-1.5 flex min-w-0 items-center gap-2 rounded-full py-0.5 pl-1.5 pr-2 transition',
          open ? 'bg-mint-soft ring-1 ring-mint/40' : 'hover:bg-foreground/4',
        )}
      >
        <BotFace avatar={bot.avatar} name={name} size={26} running={statusBySession[bot.session_id] === 'running'} />
        <span className="min-w-0 truncate text-base font-bold text-foreground">{name}</span>
        <span className="relative shrink-0">
          <ChevronDown className={clsx('size-4 text-muted transition', open && 'rotate-180 text-mint-ink')} />
          {othersUnread > 0 && (
            <span
              aria-label={t('bots.othersUnread', { count: othersUnread })}
              className="absolute -right-2.5 -top-2 inline-flex h-3.5 min-w-3.5 items-center justify-center rounded-full bg-cyan px-0.5 font-mono text-3xs font-bold text-accent-foreground"
            >
              {countLabel(othersUnread)}
            </span>
          )}
        </span>
      </button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="gap-2 max-md:px-3 max-md:pt-3" aria-describedby={undefined} closeLabel={t('common.close')}>
          <BotSwitchList current={bot.handle} onDone={() => setOpen(false)} />
        </DialogContent>
      </Dialog>
    </>
  );
}

/** Every Bot, the main Bot first: what each is doing or last said, unread, and running.
 *  Picking one opens its conversation; Add opens the shared add dialog, and is not there
 *  once every place for a custom Bot is taken (D12), as on the sidebar strip. Mounted
 *  only while the sheet is open, so only then does it follow the Inbox feed for the
 *  previews, and hold the order the user is picking from (D13). */
function BotSwitchList({ current, onDone }: { current: string; onDone: () => void }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { bots, mainBotUnavailable, canManage, atLimit, openProfile } = useBots();
  // The rows' previews follow the Inbox feed while the sheet is open.
  useWorkbenchInbox();
  // No Bot moves under the finger picking one.
  useBotOrderHold(true);
  return (
    <>
      <div className="flex items-center justify-between gap-3 px-1 pr-8">
        <DialogTitle className="text-lg font-bold">{t('bots.sectionLabel')}</DialogTitle>
        {canManage && !atLimit && (
          <Button
            type="button"
            variant="outline"
            size="xs"
            className="gap-1 rounded-full"
            onClick={() => {
              onDone();
              openProfile({ kind: 'create' });
            }}
          >
            <UserPlus className="size-3.5" />
            {t('bots.add')}
          </Button>
        )}
      </div>
      <ul className="flex flex-col gap-1">
        {bots.map((bot) => {
          const unavailable = bot.builtin && Boolean(mainBotUnavailable);
          return (
            <li key={bot.handle}>
              <BotSwitchRow
                bot={bot}
                selected={bot.handle === current}
                disabled={unavailable}
                onPick={() => {
                  if (unavailable) return;
                  onDone();
                  if (bot.handle !== current) navigate(botSessionPath(bot));
                }}
              />
            </li>
          );
        })}
      </ul>
    </>
  );
}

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
  const said = disabled ? t('workbench.home.mainBotUnavailable') : (messageExcerpt(row?.preview_text) || role);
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
