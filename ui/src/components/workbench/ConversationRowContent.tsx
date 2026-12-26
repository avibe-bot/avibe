import type { ReactNode } from 'react';
import { clsx } from 'clsx';

export interface ConversationRowBodyProps {
  /** Leading 32 px avatar (partner or backend face), or null when none applies. */
  face: ReactNode;
  /** Primary title element on line 1 (e.g., plain span on TopicRow, Link with optional inline Project on InboxRow). */
  title: ReactNode;
  /** Trailing element on line 1 (e.g., TopicCount pill). */
  line1End?: ReactNode;
  /** Line 2 summary text or skeleton placeholder. When null/undefined, line 2 holds only time/action. */
  summary?: ReactNode;
  /** Trailing timestamp on line 2. */
  time?: ReactNode;
  /** Optional inline hover/focus action on line 2 (e.g., Mark read replacing time on desktop hover). */
  line2End?: ReactNode;
  /** When true, marks the inner flex wrapper `pointer-events-none` (used by TopicRow's long-press touch handler). */
  pointerEventsNone?: boolean;
  /** Optional class override on the outer layout row. */
  className?: string;
}

/** Visual body of the shared 54 px two-line conversation row (TopicRow variant B & InboxRow variant 2).
 *  Line 1: optional 32 px face, single-line truncating title, trailing count pill.
 *  Line 2: single-line truncating summary (or skeleton), trailing timestamp / hover action. */
export function ConversationRowBody({
  face,
  title,
  line1End,
  summary,
  time,
  line2End,
  pointerEventsNone,
  className,
}: ConversationRowBodyProps) {
  return (
    <span className={clsx('flex min-w-0 flex-1 items-center gap-3', pointerEventsNone && 'pointer-events-none', className)}>
      {face}
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-2">
          {title}
          {line1End}
        </span>
        <span className="flex min-w-0 items-baseline gap-2">
          <span className="min-w-0 flex-1 truncate text-scope-body leading-[1.125rem] text-muted">
            {summary ?? null}
          </span>
          {time}
          {line2End}
        </span>
      </span>
    </span>
  );
}
