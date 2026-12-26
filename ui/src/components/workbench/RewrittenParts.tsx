import { useEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import clsx from 'clsx';
import { PenLine } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { REVISION_SHOWN_DWELL_MS } from '../../lib/messageRevision';
import { MessageVersionsSheet } from './MessageVersionsSheet';

/** The stamp of a withdrawn message after the Bot's name: quieter than the name, and never cut (a long name gives way first). */
export function HeadStamp({
  children,
  title,
}: {
  children: ReactNode;
  title?: string;
}) {
  return (
    <span
      data-head-stamp=""
      title={title}
      className="shrink-0 whitespace-nowrap text-[11px] tabular-nums text-muted"
    >
      {children}
    </span>
  );
}

/**
 * Said in the line under a bubble, which holds what is true of this message; the head says who speaks
 * (ui/design: chat/changed). `news`: the reader has not seen this change yet, in the unread's mint and
 * dot, and in words for whoever hears the page. One element from the first change on, so that five
 * changes in a row move nothing. Never part of what a reader copies or quotes from the conversation.
 * Rewritten, in ink, is a way in to the earlier versions (`onOpen`); edited keeps none, so it is a
 * statement in the time's grey.
 */
export function ChangedMark({ kind, news = false, title, className, onOpen, open }: {
  kind: 'rewritten' | 'edited';
  news?: boolean;
  title?: string;
  className?: string;
  onOpen?: () => void;
  open?: boolean;
}) {
  const { t } = useTranslation();
  const Mark = onOpen ? 'button' : 'span';
  return (
    <Mark
      {...{ [`data-message-${kind}`]: '' }}
      {...(onOpen ? { type: 'button' as const, onClick: onOpen, 'aria-haspopup': 'dialog' as const, 'aria-expanded': open } : {})}
      title={title}
      className={clsx(
        'inline-flex shrink-0 select-none items-center gap-1 whitespace-nowrap text-[11px] leading-none',
        kind === 'edited' ? 'text-muted' : ['font-medium', news ? 'text-mint-ink' : 'text-foreground/80'],
        className,
      )}
    >
      {news && <span className="size-1.5 shrink-0 rounded-full bg-mint" aria-hidden="true" />}
      <PenLine className="size-3 shrink-0" aria-hidden="true" />
      <span aria-hidden={news || undefined}>{t(kind === 'rewritten' ? 'chat.rewrittenMark' : 'chat.messageEditedTag')}</span>
      {news && <span data-since-line="" className="sr-only">{t('chat.rewrittenSinceLastLooked')}</span>}
    </Mark>
  );
}

/**
 * 「改过」 under a partner's bubble: a tap opens the earlier versions. Its target lies over the line, which
 * grows no taller: 40 px, from the bubble's empty edge to the end of the gap below, never into the next row.
 * With buttons right above (`belowButtons`) it keeps clear of them too.
 */
export function RewrittenMark({ sessionId, messageId, revision, news, title, fontSize, belowButtons }: {
  sessionId: string;
  messageId: string;
  revision: number | undefined;
  news: boolean;
  title?: string;
  fontSize?: string;
  belowButtons: boolean;
}) {
  const [open, setOpen] = useState(false);
  // Each opening starts over, on the newest version; the closing sheet keeps what it shows until it is gone.
  const [opening, setOpening] = useState(0);
  return (
    <>
      <ChangedMark
        kind="rewritten"
        news={news}
        title={title}
        open={open}
        onOpen={() => {
          setOpening((had) => had + 1);
          setOpen(true);
        }}
        className={clsx('relative pl-1 after:absolute after:-bottom-[13px] after:-inset-x-3', belowButtons ? 'after:-top-1' : 'after:-top-[15px]')}
      />
      {opening > 0 && (
        <MessageVersionsSheet key={opening} open={open} onOpenChange={setOpen} sessionId={sessionId} messageId={messageId} revision={revision} fontSize={fontSize} />
      )}
    </>
  );
}

/**
 * The last child inside a rewritten agent bubble: a sentinel without height at its
 * end, observed to report `(messageId, revision)` once it has been on screen.
 */
export function BubbleRevisionFooter({
  messageId,
  revision,
  surfaceVisible = true,
  transcriptHydrated = true,
  transcriptScrollRef,
  onRevisionShown,
}: {
  messageId: string;
  revision: number | undefined;
  surfaceVisible?: boolean;
  transcriptHydrated?: boolean;
  transcriptScrollRef?: RefObject<HTMLDivElement | null>;
  onRevisionShown?: (messageId: string, revision: number) => void;
}) {
  const targetRef = useRef<HTMLSpanElement | null>(null);
  const rev = typeof revision === 'number' && Number.isFinite(revision) ? revision : null;
  const shouldObserve = rev !== null && rev > 1 && Boolean(onRevisionShown);

  useEffect(() => {
    if (!shouldObserve || !surfaceVisible || !transcriptHydrated || rev === null || !onRevisionShown) {
      return undefined;
    }
    const node = targetRef.current;
    if (!node || typeof IntersectionObserver === 'undefined') return undefined;

    let reported = false;
    let dwellTimer: number | null = null;
    const clearDwell = () => {
      if (dwellTimer !== null) {
        window.clearTimeout(dwellTimer);
        dwellTimer = null;
      }
    };
    const observer = new IntersectionObserver(
      (entries) => {
        if (reported) return;
        const latest = entries[entries.length - 1];
        if (!latest) return;
        if (latest.isIntersecting) {
          if (dwellTimer === null) {
            dwellTimer = window.setTimeout(() => {
              dwellTimer = null;
              if (reported) return;
              reported = true;
              onRevisionShown(messageId, rev);
              observer.disconnect();
            }, REVISION_SHOWN_DWELL_MS);
          }
        } else {
          clearDwell();
        }
      },
      {
        root: transcriptScrollRef?.current ?? null,
        threshold: 0,
      },
    );
    observer.observe(node);
    return () => {
      clearDwell();
      observer.disconnect();
    };
  }, [
    shouldObserve,
    surfaceVisible,
    transcriptHydrated,
    messageId,
    rev,
    transcriptScrollRef,
    onRevisionShown,
  ]);

  if (shouldObserve) {
    return (
      <span
        ref={targetRef}
        data-revision-end-sentinel=""
        aria-hidden="true"
        className="pointer-events-none -mt-px block h-px w-full"
      />
    );
  }

  return null;
}
