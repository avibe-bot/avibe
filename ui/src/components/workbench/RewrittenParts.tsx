import { forwardRef, useEffect, useRef, type ReactNode, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';

/** The stamp after the Bot's name: quieter than the name, and never cut (a long name gives way first). */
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

/** The line at the foot of the bubble: the mark of the unread divider (mint dot, mint label), without its rules. */
export const SinceLine = forwardRef<HTMLParagraphElement, { children: ReactNode }>(
  function SinceLine({ children }, ref) {
    return (
      <p
        ref={ref}
        data-since-line=""
        className="mt-2 flex items-center gap-1.5 text-[11px] font-medium leading-4 text-mint-ink"
      >
        <span className="size-1.5 shrink-0 rounded-full bg-mint" aria-hidden="true" />
        <span>{children}</span>
      </p>
    );
  },
);

/**
 * Renders the last child inside a rewritten agent bubble: the `SinceLine` when
 * due, otherwise a zero-layout-height end-of-bubble sentinel, and observes it
 * with an `IntersectionObserver` to report `(messageId, revision)` once it has
 * been on screen.
 */
export function BubbleRevisionFooter({
  messageId,
  revision,
  showSinceLine,
  transcriptScrollRef,
  onRevisionShown,
}: {
  messageId: string;
  revision: number | undefined;
  showSinceLine: boolean;
  transcriptScrollRef?: RefObject<HTMLDivElement | null>;
  onRevisionShown?: (messageId: string, revision: number) => void;
}) {
  const { t } = useTranslation();
  const targetRef = useRef<HTMLParagraphElement | HTMLSpanElement | null>(null);
  const rev = typeof revision === 'number' && Number.isFinite(revision) ? revision : null;
  const shouldObserve = rev !== null && rev > 1 && Boolean(onRevisionShown);

  useEffect(() => {
    if (!shouldObserve || rev === null || !onRevisionShown) return undefined;
    const node = targetRef.current;
    if (!node || typeof IntersectionObserver === 'undefined') return undefined;

    let reported = false;
    const observer = new IntersectionObserver(
      (entries) => {
        if (reported) return;
        for (const entry of entries) {
          if (entry.isIntersecting) {
            reported = true;
            onRevisionShown(messageId, rev);
            observer.disconnect();
            break;
          }
        }
      },
      {
        root: transcriptScrollRef?.current ?? null,
        threshold: 0,
      },
    );
    observer.observe(node);
    return () => {
      observer.disconnect();
    };
  }, [shouldObserve, messageId, rev, transcriptScrollRef, onRevisionShown, showSinceLine]);

  if (showSinceLine) {
    return (
      <SinceLine ref={targetRef as RefObject<HTMLParagraphElement | null>}>
        {t('chat.rewrittenSinceLastLooked')}
      </SinceLine>
    );
  }

  if (shouldObserve) {
    return (
      <span
        ref={targetRef as RefObject<HTMLSpanElement | null>}
        data-revision-end-sentinel=""
        aria-hidden="true"
        className="pointer-events-none -mt-px block h-px w-full"
      />
    );
  }

  return null;
}
