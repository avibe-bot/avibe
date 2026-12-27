// The message a bubble answers, at its top (ui/design: point): quiet words over a hairline, so the bubble stays one
// surface. A tap goes to that message.
import { Quote } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { MessageQuote as Quoted } from '../../context/ApiContext';

export function MessageQuote({ quote, onOpen }: { quote: Quoted; onOpen?: () => void }) {
  const { t } = useTranslation();
  const there = quote.state === 'ok';
  const words = !there
    ? t('chat.quote.withdrawn')
    : quote.kind === 'image'
      ? t('chat.quote.picture')
      : quote.kind === 'file' ? quote.name || t('chat.quote.file') : quote.text;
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
