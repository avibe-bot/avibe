import type { TFunction } from 'i18next';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi } from '../../../context/ApiContext';
import { useBots } from '../../../context/BotsContext';
import { useToast } from '../../../context/ToastContext';
import { errorMessage } from '@/lib/errorMessage';
import type { Bot, BotRemovalCounts } from '@/lib/bots';
import { ConfirmDialog } from '../../ui/confirm-dialog';
import { formatBoundRooms } from './formatBoundRooms';

/** How long the button waits for the counts, so that it does not move under a finger. */
const COUNTS_WAIT_MS = 2_000;
/** What appears late is seen before it can be confirmed. */
const READ_BEAT_MS = 400;

/** The sentences on what stops; whatever is zero is left out. */
function whatStops(t: TFunction, { waits, stoppedCommands, groups, direct, topics }: BotRemovalCounts): string[] {
  const waiting = waits > 0 ? t('bots.removeConfirm.stops.waits', { count: waits }) : '';
  const where = formatBoundRooms(t, { groups, direct, topics });
  return [
    waiting && where ? t('bots.removeConfirm.stops.waitsAndRooms', { waits: waiting, where })
      : waiting ? t('bots.removeConfirm.stops.waitsOnly', { waits: waiting })
        : where ? t('bots.removeConfirm.stops.roomsOnly', { where }) : '',
    stoppedCommands > 0 ? t('bots.removeConfirm.stops.commands', { count: stoppedCommands }) : '',
  ].filter(Boolean);
}

/** Removing a Bot asks once, from the Agents page and the sidebar strip alike
 *  (ui/design: agents/bots-redesign/remove-bot), and says what stays: its
 *  conversation and memory are kept, and its Agent returns to the Agents list
 *  (docs/plans/bots.md D1); and what stops, as far as the server can say.
 *  `onRemoved` runs after the server has removed it. */
export const RemoveBotDialog: React.FC<{
  bot: Bot;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onRemoved?: () => void;
}> = ({ bot, open, onOpenChange, onRemoved }) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const { afterWrite, displayName } = useBots();
  const name = displayName(bot);
  // undefined: not answered yet; null: the server cannot say, and the question stands without it.
  const [counts, setCounts] = useState<BotRemovalCounts | null | undefined>(undefined);
  const [readable, setReadable] = useState(false);
  // Every opening asks anew, and so does another Bot.
  const question = open ? bot.handle : null;
  const [asked, setAsked] = useState(question);
  if (asked !== question) {
    setAsked(question);
    // Closing keeps the numbers: the sheet fades out as it was read.
    if (question) {
      setCounts(undefined);
      setReadable(false);
    }
  }
  useEffect(() => {
    if (!open) return;
    let live = true;
    const settle = (next: BotRemovalCounts | null) => {
      if (!live) return;
      live = false;
      clearTimeout(timer);
      setCounts(next);
    };
    const timer = setTimeout(() => settle(null), COUNTS_WAIT_MS);
    api.getBotRemovalCounts(bot.handle).then(settle, () => settle(null));
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [api, bot.handle, open]);
  const stops = counts ? whatStops(t, counts) : [];
  const answered = counts !== undefined;
  const beat = stops.length > 0 ? READ_BEAT_MS : 0;
  useEffect(() => {
    if (!question || !answered) return;
    const timer = setTimeout(() => setReadable(true), beat);
    return () => clearTimeout(timer);
  }, [question, answered, beat]);
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      destructive
      title={t('bots.removeConfirm.title', { name })}
      // SCRATCH (chat to partner): one that was a chat goes back to where that chat stood. Its Tasks and Watches
      // go on there (Product, 2026-12-30), so the server's counts leave them out for such a partner.
      description={bot.from_chat
        ? bot.from_chat.project_name
          ? t('bots.removeConfirm.bodyFromChat', { project: bot.from_chat.project_name, title: bot.from_chat.title ?? '' })
          : t('bots.removeConfirm.bodyFromChatNoProject', { title: bot.from_chat.title ?? '' })
        : t('bots.removeConfirm.body')}
      confirmLabel={t('bots.menu.remove')}
      confirmDisabled={!readable}
      onConfirm={async () => {
        try {
          await api.removeBot(bot.handle);
          showToast(t('bots.removed', { name }), 'success');
          onOpenChange(false);
          onRemoved?.();
        } catch (err) {
          showToast(errorMessage(err) || t('bots.removeFailed'), 'error');
        } finally {
          void afterWrite();
        }
      }}
    >
      {stops.length > 0 ? (
        <div data-bot-removal-stops="" className="flex flex-col gap-1 text-sm leading-relaxed text-foreground">
          {stops.map((sentence) => <p key={sentence}>{sentence}</p>)}
        </div>
      ) : null}
    </ConfirmDialog>
  );
};
