// The message a bubble answers, at its top (ui/design: point): quiet words over a hairline, so the bubble stays one
// surface. A tap goes to that message.
import { ArrowRight, Mail, Quote, X } from 'lucide-react';
import { useMemo, useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import type { MessageQuote as Quoted } from '../../context/ApiContext';
import { sessionDraftQuotes } from '../../lib/sessionDraftQuotes';
import { Button } from '../ui/button';
import { sanitizeStrangerName } from './contacts/friendsModel';
import { letterHead } from './contacts/lettersListModel';
import { mailPath, opened } from './contacts/mailRoute';
import { parseListedLetter, type ListedLetter } from './letters/lettersListApi';

/** The letter a quote is of, as the list 「邮件」 has it. Null where this reader may not read letters. */
const letterOf = (quote: Quoted | null) => (quote?.kind === 'letter' && quote.letter ? parseListedLetter(quote.letter) : null);

/** Whom a letter's line names, as its row in the list does: the other side. A name a stranger gave itself is
 *  its own claim, so there the address stands, which is the fact. */
function otherSide(letter: ListedLetter): string {
  const claimed = letter.who.kind === 'stranger' || letter.who.kind === 'address' || letter.who.own === true; // As in the list.
  const name = letter.who.name ? sanitizeStrangerName(letter.who.name).trim() : '';
  return claimed || !name ? letter.who.address : name;
}

/** A letter this partner wrote says to whom, with the list's arrow; one it got names its writer and needs none. */
function ToWhom({ mine, className }: { mine: boolean; className: string }) {
  const { t } = useTranslation();
  return mine ? <ArrowRight aria-label={t('contacts.mail.to')} className={className} /> : null;
}

function useWords(quote: Quoted | null) {
  const { t } = useTranslation();
  const letter = useMemo(() => letterOf(quote), [quote]);
  if (!quote) return null;
  if (quote.kind === 'letter') {
    if (quote.state !== 'ok') return t('chat.quote.letterGone');
    // The title, or the first sentence where a letter has none: what stands in its row of the list.
    return letter ? [otherSide(letter), letterHead(letter).head].filter(Boolean).join(' · ') : t('chat.quote.letter');
  }
  if (quote.state !== 'ok') return t('chat.quote.withdrawn');
  if (quote.kind === 'image') return t('chat.quote.picture');
  return quote.kind === 'file' ? quote.name || t('chat.quote.file') : quote.shown ?? quote.text;
}

/** What his next message will quote, above the box, as a picture he attached stands there. */
export function DraftQuote({ sessionId, onDrop }: { sessionId: string; onDrop: () => void }) {
  const { t } = useTranslation();
  const quote = useSyncExternalStore(sessionDraftQuotes.subscribe, () => sessionDraftQuotes.get(sessionId));
  const words = useWords(quote);
  if (!quote) return null;
  const mine = quote.state === 'ok' && Boolean(letterOf(quote)?.mine);
  return (
    <div data-draft-quote="" className="flex items-center gap-1.5 rounded-lg border border-edge bg-surface py-1 pl-2.5 pr-1 text-xs leading-5 text-muted">
      {quote.kind === 'letter' ? <Mail className="size-3.5 shrink-0" aria-hidden="true" /> : <Quote className="size-3.5 shrink-0" aria-hidden="true" />}
      <ToWhom mine={mine} className="size-3 shrink-0" />
      <span className="min-w-0 flex-1 truncate">{words}</span>
      <Button type="button" variant="ghost" size="icon" aria-label={t('chat.quote.drop')} className="size-7 shrink-0 rounded-full text-muted" onClick={onDrop}>
        <X className="size-3.5" />
      </Button>
    </div>
  );
}

export function MessageQuote({ quote, onOpen }: { quote: Quoted; onOpen?: () => void }) {
  const navigate = useNavigate();
  const words = useWords(quote);
  const letter = letterOf(quote);
  const place = letter && opened(letter);
  // A message is a jump in this chat, a letter opens where letters are read.
  const go = quote.state !== 'ok' ? undefined : quote.kind !== 'letter' ? onOpen
    : place ? () => navigate(mailPath({ tab: 'all', card: null, bot: null, open: place })) : undefined;
  return (
    <button
      type="button"
      data-message-quote=""
      disabled={!go}
      onClick={go}
      className="mb-2 flex w-full select-none items-start gap-1.5 border-b border-edge pb-2 text-left text-xs leading-5 text-muted disabled:cursor-default"
    >
      {quote.kind === 'letter' ? <Mail className="mt-1 size-3 shrink-0" aria-hidden="true" /> : <Quote className="mt-1 size-3 shrink-0" aria-hidden="true" />}
      <ToWhom mine={quote.state === 'ok' && Boolean(letter?.mine)} className="mt-1 size-3 shrink-0" />
      <span className="line-clamp-2 min-w-0 break-words">{words}</span>
    </button>
  );
}
