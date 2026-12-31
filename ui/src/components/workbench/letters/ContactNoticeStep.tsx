// The way on under a notice about his Contacts (`core/mail_key_notices.py`), drawn from the Workbench's own copy.
import { useState } from 'react';
import { ArrowRight, Check, UserPlus } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

import { formatFriendsRefusal } from '../contacts/friendsModel';
import { mailPath } from '../contacts/mailRoute';
import { defaultFriendsClient, FriendsApiError } from './friendsApi';

/** The first letter of an Avibe nobody here knows: read it, or take whoever wrote it into Contacts, at once. A question that waits in Contacts:
 *  leads to it. Where the notice counts several, to all of them. Only who manages the instance may, and for anybody else there is no such page. */
export default function ContactNoticeStep({ facts }: { facts: Record<string, unknown> }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { letters, capabilities } = useInstanceAuthorization();
  const [adding, setAdding] = useState<'at_work' | 'added' | null>(null);
  const [refused, setRefused] = useState<{ text: string; asks: boolean } | null>(null);
  if (!letters || !capabilities.can_manage_instance) return null;
  const said = (key: string) => (typeof facts[key] === 'string' && facts[key] ? (facts[key] as string) : null);
  const first = facts.event === 'first_letter';
  const address = first ? said('address') : null;
  const letter = said('letter');
  const asked = said('contact_request');
  const add = async () => {
    if (!address || adding) return;
    setAdding('at_work');
    setRefused(null);
    try {
      // Its key is another one than he knew, or somebody else has the name by now: he has read the question, and the second press is his yes.
      await defaultFriendsClient.addFriend({ address, ...(letter ? { letter } : {}), ...(refused?.asks ? { confirmed: true } : {}) });
      setAdding('added');
    } catch (err) {
      const why = err instanceof FriendsApiError ? err : null;
      const there = why?.refusal.error === 'already_friend';
      setAdding(there ? 'added' : null);
      if (there) return;
      setRefused({
        text: why ? formatFriendsRefusal(why.refusal, t, { context: 'add', timedOut: why.noServerAnswer }) : t('contacts.mailFriends.refusal.timedOut'),
        asks: why?.refusal.error === 'confirm',
      });
    }
  };
  return (
    <span className="flex flex-wrap items-center gap-2">
      <Button
        type="button"
        size="2xs"
        variant="secondary"
        onClick={() => navigate(first
          ? mailPath({ tab: 'strangers', card: null, bot: null, open: letter })
          : `/contacts${asked ? `?ask=${encodeURIComponent(asked)}` : ''}`)}
      >
        {t(!first ? 'chat.failureNextStep.openContacts' : address ? 'chat.failureNextStep.openFirstLetter' : 'chat.failureNextStep.openFirstLetters')}
        <ArrowRight />
      </Button>
      {adding === 'added' ? (
        <span role="status" className="inline-flex items-center gap-1 px-0.5 text-[11px] text-muted-foreground">
          <Check aria-hidden="true" className="size-3" />
          {t('contacts.mail.thread.added')}
        </span>
      ) : address ? (
        <Button type="button" size="2xs" variant="secondary" disabled={adding !== null} onClick={() => void add()}>
          <UserPlus />
          {t(refused?.asks ? 'contacts.mailFriends.add.confirmSubmit' : 'contacts.mailFriends.strangers.add')}
        </Button>
      ) : null}
      {refused ? <span role="alert" className="basis-full px-0.5 text-[11px] text-destructive-ink">{refused.text}</span> : null}
    </span>
  );
}
