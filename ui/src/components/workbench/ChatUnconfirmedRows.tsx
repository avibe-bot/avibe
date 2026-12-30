import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, RotateCcw, Trash2 } from 'lucide-react';
import clsx from 'clsx';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { readMessageAttachments } from '../../lib/messageAttachments';
import { Button } from '../ui/button';
import { isUnconfirmedRow } from '../../lib/unconfirmedRow';
import { RowSign } from './topics/RowSign';
import { transcriptRowKey } from './usePendingSends';
import { QueuedAttachmentGroup, QueuedAttachmentSheet } from './QueuedAttachments';

// ui/design: chat/queue-unconfirmed — a message the person typed into a running Turn whose
// delivery Avibe has no receipt for. While that Turn may still take it the row has the eyes, for Avibe has it, and
// nothing to do. Once the Turn has ended and the delivery is still unconfirmed, the row stays until the
// person acts: Send again sends it as a new message, Remove drops it. Avibe never sends it itself.
// A message the server held and then refused for certain stands here too, and says that it was not sent.
// Neither is part of the queue proper, so they are drawn apart from the queue strip, on the same
// surface, with no header.

const SteerRow: React.FC<{
  item: WorkbenchMessage;
  onSendAgain: (item: WorkbenchMessage) => void;
  onRemove: (id: string) => void;
}> = ({ item, onSendAgain, onRemove }) => {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const textRef = useRef<HTMLParagraphElement>(null);
  const ended = isUnconfirmedRow(item);
  const reason = item.unsent_reason === 'sender_access_lost' ? t('chat.queue.unconfirmed.reasons.sender_access_lost') : item.error?.message?.trim();
  const status = !item.unsent
    ? t('chat.queue.unconfirmed.status')
    : reason ? t('chat.queue.unconfirmed.unsentReason', { reason }) : t('chat.queue.unconfirmed.unsent');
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
      data-unconfirmed-row={ended ? 'true' : 'sending'}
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
      {attachments.length > 0 && (
        <div className="col-span-2 flex flex-wrap items-center gap-2 md:col-span-1 md:col-start-1 md:row-start-2">
          <QueuedAttachmentGroup
            attachments={attachments}
            expanded={attachmentsOpen}
            onToggle={() => setAttachmentsOpen((v) => !v)}
            onFocusEscape={() => textRef.current?.focus()}
          />
          {attachmentsOpen && <QueuedAttachmentSheet attachments={attachments} />}
        </div>
      )}
      {ended ? (
        <span role="status" className={clsx('flex min-w-0 items-center gap-1.5 text-[12.5px] text-gold-ink md:col-start-1 md:text-[11.5px]', attachments.length > 0 ? 'md:row-start-3' : 'md:row-start-2')}>
          <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-gold shadow-glow-dot-gold" />
          <span className="min-w-0 break-words">{status}</span>
        </span>
      ) : (
        <span role="status" className={clsx('flex min-w-0 items-center gap-1.5 text-[12.5px] text-muted md:col-start-1 md:text-[11.5px]', attachments.length > 0 ? 'md:row-start-3' : 'md:row-start-2')}>
          {item.seen_at ? <RowSign count={0} seen /> : (
            <>
              <Loader2 aria-hidden className="size-3 shrink-0 animate-spin" />
              <span className="min-w-0">{t('chat.pendingSend.sending')}</span>
            </>
          )}
        </span>
      )}
      {ended && <span className={clsx('flex shrink-0 items-center gap-1 md:col-start-2 md:row-start-1', attachments.length > 0 ? 'md:row-span-3' : 'md:row-span-2')}>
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
      </span>}
    </div>
  );
};

/** Typed messages without a delivery receipt, one row each: sending while their Turn may still take them, unconfirmed once it ended. */
export const UnconfirmedRows: React.FC<{
  rows: WorkbenchMessage[];
  onSendAgain: (item: WorkbenchMessage) => void;
  onRemove: (id: string) => void;
}> = ({ rows, onSendAgain, onRemove }) => {
  if (rows.length === 0) return null;
  return (
    <div className="motion-appear shrink-0 px-4 pb-2 md:px-8">
      <div className="mx-auto flex max-h-[40vh] w-full max-w-[1080px] flex-col gap-2 overflow-y-auto">
        {rows.map((item) => (
          <SteerRow key={transcriptRowKey(item)} item={item} onSendAgain={onSendAgain} onRemove={onRemove} />
        ))}
      </div>
    </div>
  );
};
