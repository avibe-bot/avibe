// What stands between a mailbox and avibe.bot, in the words of the page: before it is open, while it opens, and once it is.
import type { TFunction } from 'i18next';

import type { MailboxWaits } from './partnerMailboxApi';

const toDo = (waits: MailboxWaits, t: TFunction): string | null =>
  waits === 'allow' ? t('letters.mailbox.card.waitsAllow') : waits === 'pair_again' ? t('letters.mailbox.card.waitsPairAgain') : null;

/** It has been taken back: whoever wants it presses once more. */
export const notOpenedText = (why: MailboxWaits, t: TFunction): string =>
  t('letters.mailbox.open.notOpened', { why: toDo(why, t) ?? t('letters.mailbox.open.unreached') });

/** An earlier version has left it like this, or another window opens it at this moment. It goes on by itself. */
export const openingText = (waits: MailboxWaits, t: TFunction): string => toDo(waits, t) ?? t('letters.mailbox.card.waitsLater');

/** Open and known, and nothing arrives for the moment. */
export const unreachedText = (waits: MailboxWaits, t: TFunction): string => toDo(waits, t) ?? t('letters.mailbox.card.unreached');
