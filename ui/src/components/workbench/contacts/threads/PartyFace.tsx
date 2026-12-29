// The other side's face, in the list of threads, in an open one and on the card of a letter that waits. A file of its own: the card
// stands in a chat, and must not bring the whole list along.
import clsx from 'clsx';
import { QuestionMark, UserX } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';

import { monogramInitial } from '../friendsModel';
import { partyName, type MailParty } from './threadsModel';

/** The face of the other side: a friend's partner has its own; an address, its initial; one that uses a name he
 *  knows without proof, a question mark in gold; a mail without a sender, nobody's. */
export function PartyFace({ who, size = 24, inList = false }: { who: MailParty; size?: number; inList?: boolean }) {
  if (who.nobody) {
    return (
      <span aria-hidden="true" data-party-face="nobody" style={{ width: size, height: size }} className="grid shrink-0 place-items-center rounded-full bg-field text-muted">
        <UserX className={size > 28 ? 'size-4' : 'size-3'} />
      </span>
    );
  }
  if (who.known && !who.proven) {
    return (
      <span
        aria-hidden="true"
        data-party-face="unproven"
        style={{ width: size, height: size }}
        className="grid shrink-0 place-items-center rounded-full bg-gold/15 text-gold-ink"
      >
        <QuestionMark className={size > 28 ? 'size-4' : 'size-3'} strokeWidth={2.5} />
      </span>
    );
  }
  if (who.avatar) return <BotAvatar avatar={who.avatar} name={partyName(who)} size={size} inList={inList} />;
  return (
    <span
      aria-hidden="true"
      data-party-face=""
      style={{ width: size, height: size }}
      className={clsx('grid shrink-0 place-items-center rounded-full bg-field font-semibold text-muted', size > 28 ? 'text-base' : 'text-scope-badge')}
    >
      {monogramInitial(partyName(who))}
    </span>
  );
}
