// One letter as it was written: who, to whom, when, what is known about it, and the text.
// Security: subject (optional, no subject is normal) and body are plain text inside a framed
// `<article>` labeled with the writer's address. Never Markdown, never clickable links, never images.
import { useTranslation } from 'react-i18next';

import { cn } from '@/lib/utils';

import { sanitizeDisplayText } from './friendsModel';

export interface LetterPaperProps {
  /** The writer's address. */
  address: string;
  onOpenAddress?: () => void;
  time?: string | null;
  /** Whom it was written to, as the reader calls them. */
  to: string;
  facts: string;
  /** Gold: something about this writer is not as it was. */
  warning?: boolean;
  subject: string;
  text: string;
  /** How many older ones there are, and the way to the next of them. */
  more: number;
  moreLabel?: string;
  onOpenMore?: () => void;
}

export function LetterPaper({ address, onOpenAddress, time, to, facts, warning = false, subject, text, more, moreLabel, onOpenMore }: LetterPaperProps) {
  const { t } = useTranslation();
  const cleanSubject = sanitizeDisplayText(subject).trim();
  const authorLabel = t('contacts.mailFriends.quiet.letter.authorFrameLabel', { address });
  const moreLine = moreLabel ?? t('contacts.mailFriends.quiet.letter.more', { count: more });

  return (
    <>
      <div className="flex flex-col gap-1">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          {onOpenAddress ? (
            <button
              type="button"
              onClick={onOpenAddress}
              className="min-w-0 break-all text-left font-mono text-base font-semibold text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {address}
            </button>
          ) : (
            <span className="min-w-0 break-all font-mono text-base font-semibold text-foreground">{address}</span>
          )}
          {time ? <span className="shrink-0 text-xs text-muted">{time}</span> : null}
        </div>
        <span className="text-sm text-muted">{t('contacts.mailFriends.quiet.letter.writtenTo', { partner: to })}</span>
      </div>

      <p
        className={cn(
          'rounded-lg bg-field px-3 py-2.5 text-xs leading-relaxed',
          warning ? 'text-gold-ink' : 'text-muted',
        )}
      >
        {facts}
      </p>

      <article
        data-quiet-letter-frame=""
        aria-label={authorLabel}
        className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0"
      >
        <span className="text-xs text-muted">{authorLabel}</span>
        {cleanSubject ? (
          <h3 className="break-words text-base font-semibold leading-snug text-foreground">
            <bdi>{cleanSubject}</bdi>
          </h3>
        ) : null}
        <div data-quiet-letter-body="" className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
          <bdi>{sanitizeDisplayText(text)}</bdi>
        </div>
      </article>

      {more > 0 ? (
        onOpenMore ? (
          <button
            type="button"
            onClick={onOpenMore}
            className="self-start text-xs text-muted underline-offset-4 hover:text-foreground hover:underline"
          >
            {moreLine}
          </button>
        ) : (
          <span className="text-xs text-muted">{moreLine}</span>
        )
      ) : null}
    </>
  );
}
