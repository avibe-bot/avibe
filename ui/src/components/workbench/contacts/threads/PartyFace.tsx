// The other side's face, in the list of threads, in an open one and on the card of a letter that waits. A file of its own: the card
// stands in a chat, and must not bring the whole list along.
import { QuestionMark, UserX } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';

import { ContactAvatar } from '../ContactAvatar';
import { partyName, type MailParty } from './threadsModel';

/** The face of the other side: a friend's partner has its own; everyone else gets a light-ground initial
 *  whose hue comes from their canonical address (`ContactAvatar`); one that uses a name he knows without
 *  proof, a question mark in gold; a mail without a sender, nobody's. */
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
  return <ContactAvatar name={partyName(who)} address={who.address} size={size} />;
}
