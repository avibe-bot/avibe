// One ask line in 现场's closed summary (ui/design: board/glance-shipped/*; kit/board/glance.tsx).
// Mark of how pressing it is, subject, chevron. Clicking opens the Agent's message at `?msg=<id>`.
import clsx from 'clsx';
import { ChevronRight } from 'lucide-react';

import type { GlanceAskItem } from '@/lib/board';

import { GLANCE_LINE_ROW, glanceMarkColumn } from './glanceHelpers';
import { WhenMark } from './WhenMark';

export interface AskLineProps {
  ask: GlanceAskItem;
  phone?: boolean;
  onOpen?: (ask: GlanceAskItem) => void;
  className?: string;
}

/**
 * One ask as a line: pressing mark (warm dot for 停着等, ink dot for 今天, nothing for 不急),
 * its subject (semibold when blocked, medium otherwise), and a trailing chevron.
 */
export function AskLine({ ask, phone = false, onOpen, className }: AskLineProps) {
  return (
    <button
      type="button"
      data-ask-id={ask.id}
      data-ask-kind={ask.kind}
      data-when={ask.when}
      data-live-m={`ask:${ask.id}`}
      onClick={() => onOpen?.(ask)}
      className={clsx(
        GLANCE_LINE_ROW,
        phone && "relative before:absolute before:inset-x-0 before:-inset-y-px before:content-['']",
        className,
      )}
    >
      <span className={glanceMarkColumn(phone)}>
        <WhenMark when={ask.when} />
      </span>
      <span
        className={clsx(
          'min-w-0 flex-1 leading-normal text-foreground underline-offset-[3px] group-hover/line:underline',
          ask.when === 'blocked' ? 'font-semibold' : 'font-medium',
          phone ? 'line-clamp-2 text-scope-heading' : 'truncate text-scope-lead',
        )}
      >
        {ask.subject}
      </span>
      <ChevronRight className="ml-2 size-4 shrink-0 text-muted transition-colors group-hover/line:text-foreground" />
    </button>
  );
}
