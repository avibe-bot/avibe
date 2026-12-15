import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { RotateCcw, Trash2 } from 'lucide-react';
import clsx from 'clsx';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { readMessageAttachments } from '../../lib/messageAttachments';
import { Button } from '../ui/button';
import { transcriptRowKey } from './usePendingSends';
import { QueuedAttachmentGroup, QueuedAttachmentSheet } from './QueuedAttachments';

// ui/design: chat/queue-unconfirmed — a message the person typed into a running Turn whose
// delivery Avibe never learned the outcome of, after that Turn ended. The row stays until the
// person acts: Send again sends it as a new message, Remove drops it. Avibe never sends it itself.
// It is not part of the queue (it holds nothing back), so it is drawn apart from the queue strip,
// on the same surface, with no header.

const UnconfirmedRow: React.FC<{
  item: WorkbenchMessage;
  onSendAgain: (item: WorkbenchMessage) => void;
  onRemove: (id: string) => void;
}> = ({ item, onSendAgain, onRemove }) => {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const textRef = useRef<HTMLParagraphElement>(null);
  const attachments = readMessageAttachments(item.content);
  // A message of files alone: the first file names it, as in the queue strip.
  const words = item.text?.trim()
    ? item.text
    : attachments.length > 1
      ? t('chat.queue.attachments.summary', {
          name: attachments[0].name || t('chat.queue.attachments.untitled'),
          count: attachments.length - 1,
        })
      : attachments[0]
        ? attachments[0].name || t('chat.queue.attachments.untitled')
        : '';
  const toggle = () => {
    // A click that ends a text selection leaves the selection alone.
    if (window.getSelection()?.toString()) return;
    setExpanded((v) => !v);
  };
  return (
    <div
      role="status"
      data-unconfirmed-row="true"
      className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-2 rounded-xl border border-cyan/25 bg-cyan/[0.04] px-3.5 py-3 backdrop-blur-xl md:gap-y-0.5 md:py-2.5"
    >
      <p
        ref={textRef}
        role="button"
        tabIndex={0}
        aria-expanded={expanded}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            setExpanded((v) => !v);
          }
        }}
        className={clsx(
          'col-span-2 max-h-[30vh] cursor-pointer select-text overflow-y-auto break-words text-[15px] leading-snug text-foreground md:col-span-1 md:row-start-1 md:text-[13.5px]',
          expanded ? 'whitespace-pre-wrap' : 'whitespace-pre-wrap md:truncate md:whitespace-nowrap',
        )}
      >
        {words}
      </p>
      <span className="flex min-w-0 items-center gap-1.5 text-[12.5px] text-gold-ink md:text-[11.5px]">
        <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-gold shadow-glow-dot-gold" />
        <span className="min-w-0">{t('chat.queue.unconfirmed.status')}</span>
      </span>
      <span className="flex shrink-0 items-center gap-1 md:col-start-2 md:row-span-2 md:row-start-1">
        <Button
          type="button"
          variant="text"
          size="sm"
          data-unconfirmed-send-again=""
          onClick={() => onSendAgain(item)}
          className="h-10 gap-1.5 border border-mint/40 bg-mint-soft/60 px-3 md:h-7 md:px-2.5 md:text-xs"
        >
          <RotateCcw className="size-3.5" aria-hidden="true" />
          {t('chat.queue.unconfirmed.sendAgain')}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onClick={() => onRemove(item.id)}
          aria-label={t('chat.queue.unconfirmed.remove')}
          title={t('chat.queue.unconfirmed.remove')}
          className="size-10 text-muted hover:bg-destructive/10 hover:text-destructive-ink md:size-7"
        >
          <Trash2 className="size-3.5" aria-hidden="true" />
        </Button>
      </span>
      {attachments.length > 0 && (
        <div className="col-span-2 flex flex-wrap items-center gap-2">
          <QueuedAttachmentGroup
            attachments={attachments}
            expanded={attachmentsOpen}
            onToggle={() => setAttachmentsOpen((v) => !v)}
            onFocusEscape={() => textRef.current?.focus()}
          />
          {attachmentsOpen && <QueuedAttachmentSheet attachments={attachments} />}
        </div>
      )}
    </div>
  );
};

/** Typed messages whose delivery stayed unconfirmed after their Turn ended, one row each. */
export const UnconfirmedRows: React.FC<{
  rows: WorkbenchMessage[];
  onSendAgain: (item: WorkbenchMessage) => void;
  onRemove: (id: string) => void;
}> = ({ rows, onSendAgain, onRemove }) => {
  if (rows.length === 0) return null;
  return (
    <div className="motion-appear shrink-0 px-4 pb-2 md:px-8">
      <div className="mx-auto flex w-full max-w-[1080px] flex-col gap-2">
        {rows.map((item) => (
          <UnconfirmedRow key={transcriptRowKey(item)} item={item} onSendAgain={onSendAgain} onRemove={onRemove} />
        ))}
      </div>
    </div>
  );
};
