// What waits for his answer in 通讯录, each on top of the group it would join: an Avibe that turned up in his account, and somebody a partner
// proposes. There is no page of its own for them, and where nothing waits nothing is drawn.
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, UserPlus, X } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import type { FriendProposalAnswer, LetterFriendProposal, OwnAnswer, OwnAvibeAsk } from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import type { Bot } from '@/lib/bots';

import { ContactAvatar } from './ContactAvatar';
import { formatRelativeTimestamp } from './contactsModel';
import { CARD_BUTTON } from './contactsPrimitives';
import { formatFriendsRefusal, sanitizeDisplayText } from './friendsModel';
import { OwnAccountWarning } from './OwnAccountWarning';

/** One row of a group. `focused`: a notice has led to it, so it is brought into view, once. */
function Question({ id, lead, focused = false, error, children }: { id: string; lead: ReactNode; focused?: boolean; error: string | null; children: ReactNode }) {
  const ref = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!focused || !ref.current) return;
    ref.current.scrollIntoView?.({ block: 'center' });
    ref.current.focus({ preventScroll: true });
  }, [focused]);
  return (
    <div ref={ref} tabIndex={-1} data-contact-question={id} className="flex items-start gap-3 px-3.5 py-3.5 outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
      {lead}
      <div className="flex min-w-0 flex-1 flex-col gap-2.5">
        {children}
        {error ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{error}</p> : null}
      </div>
    </div>
  );
}

/** An Avibe in the owner's account that nothing let in by itself: only the owner can answer; Managers see it read-only. */
export function OwnQuestion({ ask, now, pending, focused, isOwner = true, onAnswer }: {
  ask: OwnAvibeAsk;
  now: number;
  pending: boolean;
  focused?: boolean;
  isOwner?: boolean;
  onAnswer?: (answer: OwnAnswer) => Promise<FriendsActionResult<unknown>>;
}) {
  const { t } = useTranslation();
  const [error, setError] = useState<string | null>(null);
  const rel = formatRelativeTimestamp(ask.at, t, now);
  const appeared = t(
    ask.friend
      ? (isOwner ? 'contacts.own.ask.friendAppeared' : 'contacts.own.ask.friendAppearedManager')
      : (isOwner ? 'contacts.own.ask.appeared' : 'contacts.own.ask.appearedManager'),
  );
  // One that warns does not push "mine": under a gold line both answers are plain.
  const warned = Boolean(ask.said_by) || ask.new_key;
  const canAnswer = isOwner && Boolean(onAnswer);
  const answer = async (given: OwnAnswer) => {
    if (!onAnswer) return;
    setError(null);
    const res = await onAnswer(given);
    if (!res.ok) setError(formatFriendsRefusal(res.refusal, t, { context: 'decline', timedOut: res.timedOut }));
  };
  return (
    <Question id={ask.id} focused={focused} error={error} lead={<ContactAvatar name={ask.avibe} address={ask.avibe} size={40} />}>
      <span className="flex min-w-0 flex-col gap-0.5">
        <span className="min-w-0 break-all font-mono text-sm font-semibold text-foreground">{ask.avibe}</span>
        <span className="text-xs text-muted">{rel ? t('contacts.own.ask.metaJoin', { first: appeared, second: rel }) : appeared}</span>
      </span>
      {ask.said_by ? (
        <p className="text-xs leading-relaxed text-gold-ink">
          {t(isOwner ? 'contacts.own.ask.saidElsewhere' : 'contacts.own.ask.saidElsewhereManager', { avibe: ask.said_by })}
        </p>
      ) : null}
      {ask.new_key ? (
        <p className="text-xs leading-relaxed text-gold-ink">
          {t(isOwner ? 'contacts.own.ask.newKey' : 'contacts.own.ask.newKeyManager')}
        </p>
      ) : null}
      {canAnswer ? (
        <>
          <p className="text-sm leading-relaxed text-foreground">{t(ask.friend ? 'contacts.own.ask.friendQuestion' : 'contacts.own.ask.question')}</p>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" variant={warned ? 'secondary' : 'brand'} size="sm" className={CARD_BUTTON} disabled={pending} onClick={() => void answer('mine')}>
              <Check aria-hidden="true" />
              {t('contacts.own.mine')}
            </Button>
            <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={pending} onClick={() => void answer('not_mine')}>
              <X aria-hidden="true" />
              {t('contacts.own.notMine')}
            </Button>
          </div>
        </>
      ) : (
        <p className="text-sm leading-relaxed text-foreground">{t('contacts.own.ask.ownerOnly')}</p>
      )}
      <p className="text-xs leading-relaxed text-muted">
        {t(
          ask.friend
            ? (isOwner ? 'contacts.own.ask.friendUntil' : 'contacts.own.ask.friendUntilManager')
            : (isOwner ? 'contacts.own.ask.until' : 'contacts.own.ask.untilManager'),
        )}
      </p>
    </Question>
  );
}

/** He said 「不是我的」 of somebody he had added himself: it stays, and this stands in the place of its question, with what an Avibe in his
 *  account that is not his may mean. */
export function KeptInContacts({ id, avibe, accountHref }: { id: string; avibe: string; accountHref?: string | null }) {
  const { t } = useTranslation();
  return (
    <Question id={id} error={null} lead={<ContactAvatar name={avibe} address={avibe} size={40} />}>
      <span className="flex min-w-0 flex-col gap-0.5">
        <span className="min-w-0 break-all font-mono text-sm font-semibold text-foreground">{avibe}</span>
        <span role="status" className="text-sm text-foreground">{t('contacts.own.kept')}</span>
      </span>
      <OwnAccountWarning accountHref={accountHref} />
    </Question>
  );
}

/** A partner proposes somebody. His yes adds that address, here and at once. */
export function ProposedContact({ proposal, partnerName, avatar, pending, focused, onAnswer }: {
  proposal: LetterFriendProposal;
  partnerName: string;
  avatar?: Bot['avatar'] | null;
  pending: boolean;
  focused?: boolean;
  onAnswer: (input: { id: string; answer: FriendProposalAnswer; confirmed?: boolean }) => Promise<FriendsActionResult<unknown>>;
}) {
  const { t } = useTranslation();
  const [error, setError] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const busyRef = useRef(false);
  const answer = async (given: FriendProposalAnswer, confirmed = false) => {
    if (busyRef.current || pending) return;
    busyRef.current = true;
    setError(null);
    try {
      const res = await onAnswer({ id: proposal.id, answer: given, ...(confirmed ? { confirmed: true } : {}) });
      if (res.ok) return;
      const said = formatFriendsRefusal(res.refusal, t, { context: given === 'agree' ? 'add' : 'decline', timedOut: res.timedOut });
      if (res.refusal.error === 'confirm' && given === 'agree') {
        setConfirm(said);
        return;
      }
      setConfirm(null);
      setError(said);
    } finally {
      busyRef.current = false;
    }
  };
  const reason = sanitizeDisplayText(proposal.reason).trim();
  const words = { partner: partnerName, address: proposal.address };
  return (
    <Question id={proposal.id} focused={focused} error={error} lead={<BotAvatar avatar={avatar ?? null} name={partnerName} size={40} inList />}>
      <p className="whitespace-pre-wrap text-sm leading-relaxed text-foreground [overflow-wrap:anywhere]">
        {reason ? t('contacts.mailFriends.proposal.withReason', { ...words, reason }) : t('contacts.mailFriends.proposal.plain', words)}
      </p>
      {confirm ? <p className="whitespace-pre-line text-xs leading-relaxed text-gold-ink">{confirm}</p> : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant={confirm ? 'secondary' : 'brand'} size="sm" className={CARD_BUTTON} disabled={pending} onClick={() => void answer('agree', confirm !== null)}>
          <UserPlus aria-hidden="true" />
          {t(confirm ? 'contacts.mailFriends.add.confirmSubmit' : 'contacts.mailFriends.proposal.add')}
        </Button>
        <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={pending} onClick={() => void answer('decline')}>
          <X aria-hidden="true" />
          {t('contacts.mailFriends.proposal.dont')}
        </Button>
      </div>
    </Question>
  );
}
