// What stands between a mailbox and avibe.bot, in the words of the page: where it did not open, and once it is open.
import type { TFunction } from 'i18next';

import type { MailboxWaits } from './partnerMailboxApi';

const SAID = {
  allow: 'letters.mailbox.card.waitsAllow',
  pair_again: 'letters.mailbox.card.waitsPairAgain',
  other_computer: 'letters.mailbox.card.waitsOtherComputer',
  no_key: 'letters.mailbox.card.waitsNoKey',
} as const;

/** Null: avibe.bot is not reached, and that is said differently in the two places. */
const said = (waits: MailboxWaits, t: TFunction): string | null => (waits === 'later' ? null : t(SAID[waits]));

/** Not registered in time and taken back, or left like that by an earlier version: whoever wants it presses once more. */
export const notOpenedText = (why: MailboxWaits, t: TFunction): string =>
  t('letters.mailbox.open.notOpened', { why: said(why, t) ?? t('letters.mailbox.open.unreached') });

/** Open and known, and nothing arrives for the moment. */
export const unreachedText = (waits: MailboxWaits, t: TFunction): string => said(waits, t) ?? t('letters.mailbox.card.unreached');
