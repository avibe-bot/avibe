// What the reader's words answer: one small removable chip above the composer's box,
// in the row where staged files sit and drawn as they are (ui/design: board/reply-shipped/*).
// Appears only when the conversation was opened from an unanswered 找你 row that expects a reply.
import type * as React from 'react';
import clsx from 'clsx';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { useMotionPreference } from '@/lib/motion';

export interface ReplyChipProps {
  /** Subject of the armed ask; omitted when `closed` replaces the chip's words in place. */
  subject?: string;
  /** When true, replaces the chip's words in place with the muted closed sentence and omits ×. */
  closed?: boolean;
  onDismiss?: () => void;
  disabled?: boolean;
}

const keepInputFocusOnMouseDown = (event: React.MouseEvent<HTMLButtonElement>) => {
  if (event.button === 0 && !event.currentTarget.disabled) event.preventDefault();
};

export function ReplyChip({ subject = '', closed = false, onDismiss, disabled = false }: ReplyChipProps) {
  const { t } = useTranslation();
  const { reduced } = useMotionPreference();

  if (closed) {
    const closedText = t('live.reply.closed');
    return (
      <div
        title={closedText}
        data-reply-chip="closed"
        className="flex min-w-0 max-w-full items-center rounded-lg border border-edge bg-surface-2 px-2.5 py-1 text-xs leading-5 shadow-elevation-0"
      >
        <span
          key="closed"
          className={clsx(
            'min-w-0 truncate text-muted',
            !reduced &&
              'motion-safe:animate-[motion-fade-in_var(--motion-duration-fast)_var(--motion-ease-enter)_backwards]',
            'motion-reduce:animate-none',
          )}
        >
          {closedText}
        </span>
      </div>
    );
  }

  return (
    <div
      role="group"
      aria-label={t('live.reply.group', { subject })}
      title={subject}
      data-reply-chip=""
      className="flex min-w-0 max-w-full items-center gap-2 rounded-lg border border-edge bg-surface-2 py-1 pl-2.5 pr-1 text-xs shadow-elevation-0"
    >
      <span className="shrink-0 text-muted">{t('live.reply.to')}</span>
      <span className="min-w-0 truncate font-medium text-foreground">{subject}</span>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        disabled={disabled}
        onMouseDown={keepInputFocusOnMouseDown}
        onClick={onDismiss}
        aria-label={t('live.reply.remove')}
        className="relative size-5 shrink-0 text-muted hover:text-foreground pointer-coarse:before:absolute pointer-coarse:before:-inset-2.5 pointer-coarse:before:content-['']"
      >
        <X className="size-3.5" />
      </Button>
    </div>
  );
}
