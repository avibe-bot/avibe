// One letter as it was written: who, to whom, when, what is known about it, and the text.
// Security: subject (optional, no subject is normal) and body are plain text inside a framed
// `<article>` labeled with the writer's address. Never Markdown, never clickable links, never images.
import { useTranslation } from 'react-i18next';
import { Paperclip } from 'lucide-react';

import type { LetterAttachments } from '@/components/workbench/letters/lettersWire';
import { formatBytes } from '@/lib/formatBytes';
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
  /** Ordinary mail: its files by name, never a link, and what stayed behind. */
  attachments?: LetterAttachments;
  /** How many older ones there are, and the way to the next of them. */
  more: number;
  moreLabel?: string;
  onOpenMore?: () => void;
}

export function LetterPaper({ address, onOpenAddress, time, to, facts, warning = false, subject, text, attachments, more, moreLabel, onOpenMore }: LetterPaperProps) {
  const { t } = useTranslation();
  const cleanSubject = sanitizeDisplayText(subject).trim();
  const authorLabel = t('contacts.mailFriends.quiet.letter.authorFrameLabel', { address });
  const moreLine = moreLabel ?? t('contacts.mailFriends.quiet.letter.more', { count: more });

  // avibe.bot marks a link whose words name another place than it leads to.
  // What is said about it stands apart from the letter's own words, or anybody could write the same sentence.
  const plain = sanitizeDisplayText(text);
  const shown = attachments
    ? plain.split(/\(≠ (https?:\/\/[^\s()]+)\)/).map((part, i) =>
        i % 2 ? (
          <bdi key={i} data-link-remark="" className="break-all rounded bg-field px-1 py-0.5 text-xs font-medium text-gold-ink">
            {t('contacts.mailFriends.paper.reallyOpens', { url: part, interpolation: { escapeValue: false } })}
          </bdi>
        ) : (
          part
        ),
      )
    : plain;
  const files = attachments?.files ?? [];
  const left = attachments?.missing ?? [];
  const unreadable = attachments?.cut === true && !text.trim() && files.length === 0 && left.length === 0;
  const named = left
    .map((f) => {
      const name = sanitizeDisplayText(f.name);
      return f.size === null ? name : t('contacts.mailFriends.paper.file', { name, size: formatBytes(f.size) });
    })
    .reduce((acc, name) => (acc ? t('contacts.mailFriends.paper.missingJoin', { first: acc, second: name }) : name), '');
  const leftNames =
    attachments && attachments.moreMissing > 0
      ? t('contacts.mailFriends.paper.missingMore', { files: named, count: attachments.moreMissing })
      : named;

  return (
    <>
      <div className="flex flex-col gap-1">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          {onOpenAddress ? (
            <button
              type="button"
              onClick={onOpenAddress}
              className="min-w-0 break-all text-left font-mono text-base font-semibold text-foreground md:text-sm underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {address}
            </button>
          ) : (
            <span className="min-w-0 break-all font-mono text-base font-semibold text-foreground md:text-sm">{address}</span>
          )}
          {time ? <span className="shrink-0 text-xs text-muted">{time}</span> : null}
        </div>
        <span className="text-sm text-muted md:text-xs">{t('contacts.mailFriends.quiet.letter.writtenTo', { partner: to })}</span>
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
          <bdi>{shown}</bdi>
        </div>
        {files.length > 0 ? (
          <ul className="mt-1 flex flex-col gap-1.5 border-t border-border pt-3">
            {files.map((file, index) => (
              <li key={`${index}:${file.name}`} className="flex min-w-0 items-center gap-2 text-sm text-foreground">
                <Paperclip aria-hidden="true" className="size-4 shrink-0 text-muted" />
                <span className="min-w-0 truncate">
                  <bdi>{sanitizeDisplayText(file.name)}</bdi>
                </span>
                <span className="shrink-0 text-xs text-muted">{formatBytes(file.size)}</span>
              </li>
            ))}
          </ul>
        ) : null}
      </article>

      {attachments?.cut || leftNames ? (
        <div className="flex flex-col gap-1 text-xs leading-relaxed text-muted">
          {attachments?.cut ? (
            <p>{t(unreadable ? 'contacts.mailFriends.paper.unreadable' : 'contacts.mailFriends.paper.cut')}</p>
          ) : null}
          {leftNames ? <p>{t('contacts.mailFriends.paper.missing', { files: leftNames })}</p> : null}
        </div>
      ) : null}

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
