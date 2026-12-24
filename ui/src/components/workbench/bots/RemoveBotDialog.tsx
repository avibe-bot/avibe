import type { TFunction } from 'i18next';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi } from '../../../context/ApiContext';
import { useBots } from '../../../context/BotsContext';
import { useToast } from '../../../context/ToastContext';
import { errorMessage } from '@/lib/errorMessage';
import type { Bot, BotRemovalCounts } from '@/lib/bots';
import { ConfirmDialog } from '../../ui/confirm-dialog';

/** How long the button waits for the counts, so that it does not move under a finger. */
const COUNTS_WAIT_MS = 2_000;

/** The sentences on what stops; whatever is zero is left out. */
function whatStops(t: TFunction, { waits, stoppedCommands, groups, direct }: BotRemovalCounts): string[] {
  const waiting = waits > 0 ? t('bots.removeConfirm.stops.waits', { count: waits }) : '';
  const inGroups = groups > 0 ? t('bots.removeConfirm.stops.groups', { count: groups }) : '';
  const inDirect = direct > 0 ? t('bots.removeConfirm.stops.direct', { count: direct }) : '';
  const where = inGroups && inDirect
    ? t('bots.removeConfirm.stops.groupsAndDirect', { groups: inGroups, direct: inDirect })
    : inGroups || inDirect;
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
  // Every opening asks anew.
  const [askedOpen, setAskedOpen] = useState(open);
  if (askedOpen !== open) {
    setAskedOpen(open);
    if (open) setCounts(undefined);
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
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      destructive
      title={t('bots.removeConfirm.title', { name })}
      description={t('bots.removeConfirm.body')}
      confirmLabel={t('bots.menu.remove')}
      confirmDisabled={counts === undefined}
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
