import { useId } from 'react';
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
  onOpen?: (row: EnvelopeRow) => void;
  onAnswer?: (messageId: string, choice: string) => void;
  onDismiss?: (messageId: string) => void;
}

/**
 * On desktop, keep up to 2 short buttons inline beside the subject; drop the button row
 * below the subject whenever there are > 2 buttons or labels would crowd past half the row.
 */
function shouldStackButtons(phone: boolean, buttons: readonly string[]): boolean {
  if (phone || buttons.length === 0) return phone;
  if (buttons.length > 2) return true;
  if (buttons.some((label) => label.length > 14)) return true;
  return buttons.reduce((total, label) => total + label.length, 0) > 22;
}

const MetaSeparator = () => (
  <span aria-hidden="true" className="inline-block size-0.75 shrink-0 rounded-full bg-muted/70" />
);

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
  onOpen,
  onAnswer,
  onDismiss,
}: AsksRowProps) {
  const { t } = useTranslation();
  const subjectId = useId();
  const isAnswered = Boolean(row.answered_at);
  const buttons = !isAnswered && row.buttons.length > 0 ? row.buttons.slice(0, MAX_ENVELOPE_BUTTONS) : [];
  const stackButtons = shouldStackButtons(phone, buttons);

  const answeredAt = isAnswered ? formatRelativeTime(row.answered_at, t, now) : null;
  const repliedFact = answeredAt
    ? row.chosen
      ? t('live.asks.youRepliedWith', { at: answeredAt, text: row.chosen })
      : t('live.asks.youReplied', { at: answeredAt })
    : null;
  const createdAge = !isAnswered ? formatRelativeTime(row.created_at, t, now) : null;

  const subject = (
    <span
      id={subjectId}
      className={clsx(
        'line-clamp-2 wrap-anywhere leading-snug underline-offset-[3px] group-hover/ask:underline',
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
        'flex flex-wrap items-center gap-x-1.5 text-muted',
        phone ? 'text-scope-sentence' : 'text-scope-body',
      )}
    >
      {repliedFact ? (
        <>
          <span className="font-semibold text-foreground">{repliedFact}</span>
          {who && (
            <>
              <MetaSeparator />
              <span className="wrap-anywhere">{who}</span>
            </>
          )}
        </>
      ) : (
        <>
          {who && (
            <>
              <span className="wrap-anywhere">{who}</span>
              <MetaSeparator />
            </>
          )}
          <span>{createdAge}</span>
        </>
      )}
    </span>
  );

  const mainButton = (
    <button
      type="button"
      data-ask-main={row.message_id}
      onClick={() => onOpen?.(row)}
      className="group/ask press press-surface flex min-w-0 flex-1 flex-col gap-0.5 rounded-md text-left active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
    >
      {subject}
      {meta}
    </button>
  );

  const quickButtons = buttons.length > 0 && (
    <span
      className={clsx(
        'flex min-w-0 flex-wrap gap-1.5',
        !stackButtons && 'shrink-0 justify-end',
      )}
    >
      {buttons.map((label) => (
        <Button
          key={label}
          type="button"
          size="sm"
          variant="secondary"
          aria-describedby={subjectId}
          data-ask-choice={label}
          className="max-w-full"
          onClick={() => onAnswer?.(row.message_id, label)}
        >
          <span className="truncate">{label}</span>
        </Button>
      ))}
    </span>
  );

  const clearButton = (
    <button
      type="button"
      aria-label={t('live.asks.clear')}
      aria-describedby={subjectId}
      title={t('live.asks.clear')}
      onClick={() => onDismiss?.(row.message_id)}
      className={clsx(
        'press relative grid shrink-0 place-items-center rounded-full text-muted/70 hover:bg-wash hover:text-foreground active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
        phone
          ? "size-8.5 self-start before:absolute before:-inset-1.25 before:content-['']"
          : 'size-7.5',
      )}
    >
      <X className="size-4" />
    </button>
  );

  const inner = stackButtons ? (
    <div
      className={clsx(
        'flex flex-col gap-2',
        phone ? 'pb-3 pl-5 pr-2.5 pt-2.5' : 'py-2.5 pr-2.5',
      )}
      data-ask-tier={tier}
      data-ask-id={row.message_id}
    >
      <div className="flex items-start gap-2">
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
      inert={exiting || undefined}
      className={clsx(
        'grid transition-[grid-template-rows,opacity] duration-(--motion-duration-base) ease-exit motion-reduce:transition-none',
        exiting ? 'pointer-events-none grid-rows-[0fr] opacity-0' : 'grid-rows-[1fr] opacity-100',
      )}
    >
      <div className="overflow-hidden">{inner}</div>
    </div>
  );
}
