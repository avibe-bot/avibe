// One letter as it was written: who, to whom, when, what is known about it, and the text.
// Its head reads as a row of the list reads (the writer's face, writer → reader, the time), with the writer's
// address once under the name; what is known about the sender is one line under it, gold when it is a warning;
// what can be done about the letter stands under that, before the words; then the words, framed as theirs.
// Security: subject (optional, no subject is normal) and body are plain text inside a framed
// `<article>` labeled with the writer's address. Never Markdown, never clickable links, never images.
import { useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowRight, Check, Copy, Info, Paperclip, TriangleAlert } from 'lucide-react';

import type { LetterAttachments } from '@/components/workbench/letters/lettersWire';
import { useCopyAddressFeedback } from '@/components/workbench/letters/usePartnerMailbox';
import { formatBytes } from '@/lib/formatBytes';
import { cn } from '@/lib/utils';

import { monogramInitial, sanitizeDisplayText } from './friendsModel';

export interface LetterPaperProps {
  /** The writer's address. */
  address: string;
  /** What the reader calls the writer, when that is more than the address. A stranger's name is its own claim. */
  name?: string | null;
  /** The writer's face: a partner's avatar for a letter of ours. Without it, the writer's initial. */
  face?: ReactNode;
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
  /** What can be done about this letter: one place, under its head, on every page. */
  actions?: ReactNode;
}

export function LetterPaper({ address, name = null, face, onOpenAddress, time, to, facts, warning = false, subject, text, attachments, more, moreLabel, onOpenMore, actions }: LetterPaperProps) {
  const { t } = useTranslation();
  const copyFeedback = useCopyAddressFeedback();
  const addressRef = useRef<HTMLElement | null>(null);
  const copied = copyFeedback.copiedKey === address;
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

  const called = name && name.trim() && name.trim() !== address ? name.trim() : null;
  const atSign = address.lastIndexOf('@');
  const writer = called ? (
    <bdi>{called}</bdi>
  ) : (
    // A long address breaks after its @: what stands behind it, the place the letter came from, is read in one
    // piece. Only a place longer than the line breaks inside.
    <bdi className="font-mono [overflow-wrap:anywhere]">
      {address.slice(0, atSign + 1)}
      <span className="inline-block max-w-full">{address.slice(atSign + 1)}</span>
    </bdi>
  );
  // The sign says only that a fact follows, or that it is a warning: what the fact is, the words say.
  const FactsIcon = warning ? TriangleAlert : Info;
  const reader = (
    <span className="font-normal text-muted">
      <ArrowRight aria-label={t('contacts.mail.to')} className={cn('inline size-3.5 align-baseline', called ? 'mx-1.5' : 'mr-1.5')} />
      <bdi>{to}</bdi>
    </span>
  );

  return (
    <>
      <div className="flex items-start gap-3">
        {face ?? (
          <span aria-hidden="true" className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted">
            {monogramInitial(called ?? address)}
          </span>
        )}
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <div className="flex items-baseline justify-between gap-2">
            <span className="min-w-0 text-base font-semibold leading-snug text-foreground">
              {onOpenAddress ? (
                <button
                  type="button"
                  onClick={onOpenAddress}
                  className="text-left underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {writer}
                </button>
              ) : (
                writer
              )}
              {called ? reader : null}
            </span>
            {time ? <span className="shrink-0 text-xs text-muted">{time}</span> : null}
          </div>
          {/* Under the name its address; a writer known by the address alone has the reader on this line. */}
          {called ? (
            // A tap on the address copies it, as on a card.
            <button
              type="button"
              data-letter-address=""
              aria-label={t(copied ? 'letters.mailbox.card.copiedAddressAria' : 'letters.mailbox.card.copyAddressAria', { address })}
              onClick={() => void copyFeedback.copy(address, address, addressRef.current)}
              className="inline-flex max-w-full items-center gap-1.5 self-start text-left text-xs text-muted transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <bdi ref={addressRef} className="min-w-0 break-all font-mono">{address}</bdi>
              {copied ? <Check aria-hidden="true" className="size-3 shrink-0 text-mint-ink" /> : <Copy aria-hidden="true" className="size-3 shrink-0" />}
            </button>
          ) : (
            <span className="text-sm">{reader}</span>
          )}
          {copyFeedback.selectFallback ? (
            <span role="status" className="text-xs text-muted">{t('letters.mailbox.card.selectToCopy')}</span>
          ) : null}
        </div>
      </div>

      <p data-letter-facts="" className={cn('flex items-start gap-2 text-xs leading-relaxed', warning ? 'text-gold-ink' : 'text-muted')}>
        <FactsIcon aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
        <span>{facts}</span>
      </p>

      {actions ?? null}

      <article
        data-quiet-letter-frame=""
        aria-label={authorLabel}
        className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0"
      >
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
