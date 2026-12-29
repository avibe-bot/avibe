// What stands between a mailbox and avibe.bot, in the words of the page: where it did not open, and once it is open.
import type { TFunction } from 'i18next';

import type { MailboxWaits } from './partnerMailboxApi';

const toDo = (waits: MailboxWaits, t: TFunction): string | null =>
  waits === 'allow' ? t('letters.mailbox.card.waitsAllow') : waits === 'pair_again' ? t('letters.mailbox.card.waitsPairAgain') : null;

/** Not registered in time and taken back, or left like that by an earlier version: whoever wants it presses once more. */
export const notOpenedText = (why: MailboxWaits, t: TFunction): string =>
  t('letters.mailbox.open.notOpened', { why: toDo(why, t) ?? t('letters.mailbox.open.unreached') });

/** Open and known, and nothing arrives for the moment. */
export const unreachedText = (waits: MailboxWaits, t: TFunction): string => toDo(waits, t) ?? t('letters.mailbox.card.unreached');
