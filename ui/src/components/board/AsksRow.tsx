import clsx from 'clsx';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { MAX_ENVELOPE_BUTTONS, type AskTier, type EnvelopeRow } from '@/lib/board';
import { formatRelativeTime } from '@/lib/relativeTime';

export interface AsksRowProps {
  row: EnvelopeRow;
  tier: AskTier;
  /** Who raised the ask (Bot name and/or dispatched Session title), or null when omitted. */
  who: string | null;
  phone?: boolean;
  /** Reference epoch (ms) for relative timestamps; defaults to current time. */
  now?: number;
  /** True while this row is collapsing away after being cleared. */
  exiting?: boolean;
  /** True while a quick-reply send for this row is in flight. */
  answering?: boolean;
  onOpen?: (row: EnvelopeRow) => void;
  onAnswer?: (messageId: string, choice: string) => void;
  onDismiss?: (messageId: string) => void;
}

/**
 * One row of the 找你 list: subject, who raised it and when (relative), the message's
 * own quick-reply buttons (when not yet answered), and `×` to clear. Clicking the row
 * opens the Agent's message in its chat. Props only.
 */
export function AsksRow({
  row,
  tier,
  who,
  phone = false,
  now,
  exiting = false,
  answering = false,
  onOpen,
  onAnswer,
  onDismiss,
}: AsksRowProps) {
  const { t } = useTranslation();
  const isAnswered = Boolean(row.answered_at);
  const buttons = !isAnswered && row.buttons.length > 0 ? row.buttons.slice(0, MAX_ENVELOPE_BUTTONS) : [];

  const answeredAt = isAnswered ? formatRelativeTime(row.answered_at, t, now) : null;
  const repliedFact = answeredAt
    ? row.chosen
      ? t('live.asks.youRepliedWith', { at: answeredAt, text: row.chosen })
      : t('live.asks.youReplied', { at: answeredAt })
    : null;
  const createdAge = !isAnswered ? formatRelativeTime(row.created_at, t, now) : null;

  const subject = (
    <span
      className={clsx(
        'line-clamp-2 leading-snug underline-offset-[3px] group-hover/ask:underline',
        phone ? 'text-scope-heading' : 'text-scope-lead',
        isAnswered
          ? 'font-medium text-muted'
          : tier === 'read'
            ? 'font-medium text-foreground'
            : 'font-semibold text-foreground',
      )}
    >
      {row.subject}
    </span>
  );

  const meta = (
    <span
      className={clsx(
        "flex flex-wrap items-center gap-x-1.5 text-muted [&>*+*]:before:mr-1.5 [&>*+*]:before:font-normal [&>*+*]:before:text-muted [&>*+*]:before:content-['·']",
        phone ? 'text-scope-sentence' : 'text-scope-body',
      )}
    >
      {repliedFact ? (
        <>
          <span className="font-semibold text-foreground">{repliedFact}</span>
          {who && <span>{who}</span>}
        </>
      ) : (
        <>
          {who && <span>{who}</span>}
          <span>{createdAge}</span>
        </>
      )}
    </span>
  );

  const mainButton = (
    <button
      type="button"
      onClick={() => onOpen?.(row)}
      className="group/ask flex min-w-0 flex-1 flex-col gap-0.5 rounded-md text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      {subject}
      {meta}
    </button>
  );

  const quickButtons = buttons.length > 0 && (
    <span className={clsx('flex shrink-0 flex-wrap gap-1.5', !phone && 'justify-end')}>
      {buttons.map((label) => (
        <Button
          key={label}
          type="button"
          size={phone ? 'sm' : 'xs'}
          variant="secondary"
          disabled={answering}
          className={clsx('font-semibold', phone ? 'text-scope-lead' : 'text-scope-row')}
          onClick={() => onAnswer?.(row.message_id, label)}
        >
          {label}
        </Button>
      ))}
    </span>
  );

  const clearButton = (
    <button
      type="button"
      aria-label={t('live.asks.clear')}
      title={t('live.asks.clear')}
      onClick={() => onDismiss?.(row.message_id)}
      className={clsx(
        'grid shrink-0 place-items-center rounded-full text-muted/70 transition-colors hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
        phone ? 'size-8.5 self-start' : 'size-7.5',
      )}
    >
      <X className="size-4" />
    </button>
  );

  const inner = phone ? (
    <div className="flex flex-col gap-2 pb-3 pl-5 pr-2.5 pt-2.5" data-ask-tier={tier} data-ask-id={row.message_id}>
      <div className="flex items-start gap-1">
        {mainButton}
        {clearButton}
      </div>
      {quickButtons}
    </div>
  ) : (
    <div
      className="flex min-h-13.5 items-center gap-2 py-2 pr-2.5"
      data-ask-tier={tier}
      data-ask-id={row.message_id}
    >
      {mainButton}
      {quickButtons}
      {clearButton}
    </div>
  );

  return (
    <div
      aria-hidden={exiting || undefined}
      className={clsx(
        'grid transition-[grid-template-rows,opacity] duration-(--motion-duration-base) ease-exit motion-reduce:transition-none',
        exiting ? 'pointer-events-none grid-rows-[0fr] opacity-0' : 'grid-rows-[1fr] opacity-100',
      )}
    >
      <div className="overflow-hidden">{inner}</div>
    </div>
  );
}
