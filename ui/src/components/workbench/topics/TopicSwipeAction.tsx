import type { Ref } from 'react';
import { useTranslation } from 'react-i18next';
import { Archive, CircleCheck } from 'lucide-react';
import clsx from 'clsx';

import type { SessionLeaveAction } from '../useEndTopic';

/** Total left travel (px) for a phone `TopicRow`: 6 px breathing gap + 72 px button. */
export const TOPIC_ROW_SWIPE_WIDTH = 78;
/** Total left travel (px) for an iPad `SidebarTopicRow`: 4 px breathing gap + 72 px button. */
export const SIDEBAR_TOPIC_ROW_SWIPE_WIDTH = 76;

export interface TopicSwipeActionProps {
  ref: Ref<HTMLDivElement>;
  variant: 'phone' | 'sidebar';
  action: Exclude<SessionLeaveAction, null>;
  open: boolean;
  onTrigger: () => void;
}

/**
 * The single button uncovered on the right of a swiped topic row (ui/design: topics/swipe/*):
 * - partner topic (`'end'`): CircleCheck + 「结束」 / "End" in mint;
 * - ordinary chat (`'archive'`): Archive + 「归档」 / "Archive" in pink (opens ArchiveSessionDialog).
 * The outer `data-swipe-side="end"` fill spans the full width so rubber-band over-pull leaves
 * no gap; the button itself is sized to the visible 72 px tile so hit boxes, focus rings, and
 * VoiceOver frames match what is on screen. While covered (`!open`), it is off-screen, unfocusable,
 * hidden from screen readers, and inert.
 */
export function TopicSwipeAction({
  ref,
  variant,
  action,
  open,
  onTrigger,
}: TopicSwipeActionProps) {
  const { t } = useTranslation();
  const isPhone = variant === 'phone';
  const isEnd = action === 'end';
  const Icon = isEnd ? CircleCheck : Archive;
  const shortLabel = isEnd ? t('topics.swipe.end') : t('topics.swipe.archive');
  const a11yLabel = isEnd ? t('topics.menu.end') : t('workbench.sessionArchive');

  return (
    <div
      ref={ref}
      aria-hidden={!open || undefined}
      className={clsx(
        // Clip, not hidden: a dialog gives the focus back to the covered button, and a hidden box
        // would be scrolled sideways to show it, leaving the button under the row's words.
        'pointer-events-none absolute inset-0 overflow-clip',
        isPhone ? 'rounded-lg' : 'rounded-md',
      )}
    >
      <div
        data-swipe-side="end"
        className={clsx(
          'absolute inset-y-0 flex w-full items-stretch justify-start [transform:translateX(100%)]',
          isPhone ? '-right-1.5 rounded-lg' : '-right-1 rounded-md',
          isEnd ? 'bg-mint-soft' : 'bg-pink-soft',
        )}
      >
        <button
          type="button"
          data-topic-swipe-action={action}
          aria-label={a11yLabel}
          aria-hidden={!open || undefined}
          tabIndex={open ? 0 : -1}
          onClick={onTrigger}
          className={clsx(
            'flex h-full w-[72px] shrink-0 items-center justify-center transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
            isPhone ? 'flex-col gap-1 rounded-lg' : 'gap-1 rounded-md px-1',
            open ? 'pointer-events-auto' : 'pointer-events-none',
            isEnd
              ? 'text-mint-ink hover:bg-mint/20 active:bg-mint/25'
              : 'text-pink-ink hover:bg-pink/[0.15] active:bg-pink/20',
          )}
        >
          <Icon className={clsx('shrink-0', isPhone ? 'size-4.5' : 'size-3.5')} aria-hidden="true" />
          <span className="text-scope-meta font-semibold leading-none">{shortLabel}</span>
        </button>
      </div>
    </div>
  );
}
