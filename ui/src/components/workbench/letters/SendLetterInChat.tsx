// The card of a letter that waits for 「发送」 in its partner's chat. The message only names the letter: what it says and what
// became of it is read from the thread, so the card, the thread and the partner have one state.
import { useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import { useBots } from '@/context/BotsContext';
import { useMinute } from '@/lib/useMinute';

import { SendLetterCard } from '../contacts/threads/ThreadView';
import { mailPath } from '../contacts/mailRoute';
import { formatFriendsRefusal, resolvePartnerDisplayName } from '../contacts/friendsModel';
import { defaultFriendsClient, FriendsApiError } from './friendsApi';
import { useSendDecision } from './useSendDecision';
import { useThread } from './useThreads';

const nothing = () => undefined;

export default function SendLetterInChat({ letterId, line, readOnly = false }: { letterId: string; line: string; readOnly?: boolean }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const now = useMinute() * 60_000;
  const { botForHandle, displayName } = useBots();
  const { thread, gone, refresh, refreshError } = useThread(letterId, { card: true });
  const { deciding, changedLetterId, failedLetterId, failedFrom, decide } = useSendDecision(refresh);
  const [refused, setRefused] = useState<string | null>(null);
  const adding = useRef(false);
  const askedOnce = useRef<string | null>(null); // Its key is another one than he knew: he has read the question, and a second press is his yes.
  const add = async (address: string) => {
    if (adding.current) return;
    adding.current = true;
    setRefused(null);
    try {
      await defaultFriendsClient.addFriend({ address, ...(askedOnce.current === address ? { confirmed: true } : {}) });
    } catch (err) {
      if (err instanceof FriendsApiError && err.refusal.error === 'confirm') askedOnce.current = address;
      setRefused(err instanceof FriendsApiError ? formatFriendsRefusal(err.refusal, t, { context: 'add', timedOut: err.noServerAnswer }) : t('contacts.mailFriends.refusal.timedOut'));
    }
    await refresh();
    adding.current = false;
  };
  const at = thread?.letters.findIndex((item) => item.id === letterId) ?? -1;
  const letter = at < 0 ? undefined : thread?.letters[at];
  // What it answers: beside it nothing else is read.
  const answers = useMemo(() => {
    const before = at < 0 ? undefined : thread?.letters.slice(0, at).reverse().find((item) => !item.mine);
    return before ? { name: before.who.name || before.who.address, at: before.at } : null;
  }, [at, thread]);

  // It was deleted, or whoever it goes to was blocked since. The line of the message would still say that it waits.
  if (gone) return <p className="px-1 text-sm leading-relaxed text-muted">{t('contacts.mailFriends.quiet.letter.notFound')}</p>;
  // Not his to read, or it is not read yet: the line of the message, as a notification has it.
  if (!thread || !letter) return <p className="px-1 text-sm leading-relaxed text-foreground">{line}</p>;
  const { bot } = thread.partner;
  const found = bot ? botForHandle(bot) : undefined;
  return (
    <div className="flex w-full flex-col gap-2">
      <SendLetterCard
        letter={letter}
        partner={{ ...thread.partner, name: bot ? resolvePartnerDisplayName(bot, thread.partner.name, () => (found ? displayName(found) : '')) : thread.partner.name, avatar: found?.avatar ?? null }}
        subject={letter.subject ?? thread.subject}
        answers={answers}
        now={now}
        inContacts={Boolean(letter.who.id) || letter.who.kind === 'friend'}
        deciding={deciding?.answer ?? (readOnly ? 'send' : null)}
        changed={changedLetterId === letterId}
        onAddPerson={readOnly ? undefined : (address) => void add(address)}
        onDecide={readOnly ? nothing : (_, answer, from) => void decide(letter, answer, from)}
        onOpenThread={() => navigate(mailPath({ tab: 'all', card: null, bot: null, like: null, open: letterId }))}
      />
      {refused || (failedLetterId === letterId && letter.state === 'asks') ? <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">{refused ?? (failedFrom ? t('contacts.mail.send.fromGone', { address: failedFrom }) : t(refreshError ? 'contacts.mailFriends.refusal.timedOut' : 'contacts.mail.send.failed'))}</p> : null}
    </div>
  );
}
