// The message a bubble answers, at its top (ui/design: point): quiet words over a hairline, so the bubble stays one
// surface. A tap goes to that message.
import { Quote, X } from 'lucide-react';
import { useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';

import type { MessageQuote as Quoted } from '../../context/ApiContext';
import { sessionDraftQuotes } from '../../lib/sessionDraftQuotes';
import { Button } from '../ui/button';

function useWords(quote: Quoted | null) {
  const { t } = useTranslation();
  if (!quote) return null;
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
  return (
    <div data-draft-quote="" className="flex items-center gap-1.5 rounded-lg border border-edge bg-surface py-1 pl-2.5 pr-1 text-xs leading-5 text-muted">
      <Quote className="size-3.5 shrink-0" aria-hidden="true" />
      <span className="min-w-0 flex-1 truncate">{words}</span>
      <Button type="button" variant="ghost" size="icon" aria-label={t('chat.quote.drop')} className="size-7 shrink-0 rounded-full text-muted" onClick={onDrop}>
        <X className="size-3.5" />
      </Button>
    </div>
  );
}

export function MessageQuote({ quote, onOpen }: { quote: Quoted; onOpen?: () => void }) {
  const there = quote.state === 'ok';
  const words = useWords(quote);
  return (
    <button
      type="button"
      data-message-quote=""
      disabled={!there || !onOpen}
      onClick={onOpen}
      className="mb-2 flex w-full select-none items-start gap-1.5 border-b border-edge pb-2 text-left text-xs leading-5 text-muted disabled:cursor-default"
    >
      <Quote className="mt-1 size-3 shrink-0" aria-hidden="true" />
      <span className="line-clamp-2 min-w-0 break-words">{words}</span>
    </button>
  );
}
