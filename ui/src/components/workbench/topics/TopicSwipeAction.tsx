import type { MouseEvent, Ref } from 'react';
import { useTranslation } from 'react-i18next';
import { Archive, CheckCheck, CircleCheck, Mail, type LucideIcon } from 'lucide-react';
import clsx from 'clsx';

import type { SwipeSide } from '../useCardSwipe';
import type { SessionLeaveAction } from '../useEndTopic';
import type { TopicMark } from './useMarkTopic';

export type TopicSwipeButton = Exclude<SessionLeaveAction, null> | TopicMark;

/** Travel (px) each way for a phone `TopicRow`: 6 px breathing gap + 72 px button. */
export const TOPIC_ROW_SWIPE_WIDTH = 78;
/** Travel (px) each way for an iPad `SidebarTopicRow`: 4 px breathing gap + 84 px button (icon and word on one line). */
export const SIDEBAR_TOPIC_ROW_SWIPE_WIDTH = 88;

const LOOK: Record<TopicSwipeButton, { icon: LucideIcon; fill: string; ink: string }> = {
  end: { icon: CircleCheck, fill: 'bg-mint-soft', ink: 'text-mint-ink hover:bg-mint/20 active:bg-mint/25' },
  archive: { icon: Archive, fill: 'bg-pink-soft', ink: 'text-pink-ink hover:bg-pink/[0.15] active:bg-pink/20' },
  // Neither good nor grave: the Inbox's quiet grey, both ways, since mint is 「结束」 here.
  read: { icon: CheckCheck, fill: 'bg-wash', ink: 'text-muted hover:text-foreground active:bg-wash-press active:text-foreground' },
  unread: { icon: Mail, fill: 'bg-wash', ink: 'text-muted hover:text-foreground active:bg-wash-press active:text-foreground' },
};

export interface TopicSwipeActionProps {
  ref: Ref<HTMLDivElement>;
  variant: 'phone' | 'sidebar';
  /** On the left, uncovered by a pull to the right: what takes the row away. */
  start: Exclude<SessionLeaveAction, null> | null;
  /** On the right, uncovered by a pull to the left: marking the topic. */
  end: TopicMark | null;
  openSide: SwipeSide | null;
  onTrigger: (action: TopicSwipeButton, event: MouseEvent<HTMLButtonElement>) => void;
  /** The focus came to a covered button (a dialog gives it back there): the row takes it. */
  onCoveredFocus: () => void;
}

/**
 * The one button on each side of a swiped topic row (ui/design: topics/swipe/*):
 * - pulled to the right: 「结束」 / "End" in mint for a partner's topic, 「归档」 / "Archive" in pink for an
 *   ordinary chat (opens ArchiveSessionDialog);
 * - pulled to the left: 「标为未读」 / "Mark unread", or 「已读」 / "Read" while something is unread, in quiet grey.
 * Each `data-swipe-side` fill spans the full width so rubber-band over-pull leaves no gap; the button itself is
 * sized to the visible tile so hit boxes, focus rings, and VoiceOver frames match what is on screen. While
 * covered, it is off-screen, unfocusable, hidden from screen readers, and inert.
 */
export function TopicSwipeAction({
  ref,
  variant,
  start,
  end,
  openSide,
  onTrigger,
  onCoveredFocus,
}: TopicSwipeActionProps) {
  const { t } = useTranslation();
  const isPhone = variant === 'phone';
  const words: Record<TopicSwipeButton, { short: string; full: string }> = {
    end: { short: t('topics.swipe.end'), full: t('topics.menu.end') },
    archive: { short: t('topics.swipe.archive'), full: t('workbench.sessionArchive') },
    read: { short: t('workbench.inbox.swipeRead'), full: t('workbench.inbox.markRead') },
    unread: { short: t('workbench.inbox.markUnread'), full: t('workbench.inbox.markUnread') },
  };

  const side = (at: SwipeSide, action: TopicSwipeButton) => {
    const { icon: Icon, fill, ink } = LOOK[action];
    const { short, full } = words[action];
    const open = openSide === at;
    return (
      <div
        data-swipe-side={at}
        className={clsx(
          'absolute inset-y-0 flex w-full items-stretch',
          at === 'start' ? 'justify-end [transform:translateX(-100%)]' : 'justify-start [transform:translateX(100%)]',
          isPhone ? 'rounded-lg' : 'rounded-md',
          at === 'start' ? (isPhone ? '-left-1.5' : '-left-1') : (isPhone ? '-right-1.5' : '-right-1'),
          fill,
        )}
      >
        <button
          type="button"
          data-topic-swipe-action={action}
          aria-label={full}
          aria-hidden={!open || undefined}
          tabIndex={open ? 0 : -1}
          onClick={(event) => onTrigger(action, event)}
          onFocus={open ? undefined : onCoveredFocus}
          className={clsx(
            'flex h-full shrink-0 items-center justify-center whitespace-nowrap transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
            isPhone ? 'w-[72px] flex-col gap-1 rounded-lg' : 'w-[84px] gap-1 rounded-md px-1',
            open ? 'pointer-events-auto' : 'pointer-events-none',
            ink,
          )}
        >
          <Icon className={clsx('shrink-0', isPhone ? 'size-4.5' : 'size-3.5')} aria-hidden="true" />
          {/* "Mark unread" alone is too long for its tile at the size of the others, as in the Inbox. */}
          <span className={clsx('font-semibold leading-none', short.length > 7 ? 'text-2xs leading-none tracking-tight' : 'text-scope-meta')}>
            {short}
          </span>
        </button>
      </div>
    );
  };

  return (
    <div
      ref={ref}
      aria-hidden={openSide === null || undefined}
      className={clsx(
        // Clip, not hidden: a dialog gives the focus back to the covered button, and a hidden box
        // would be scrolled sideways to show it, leaving the button under the row's words.
        'pointer-events-none absolute inset-0 overflow-clip',
        isPhone ? 'rounded-lg' : 'rounded-md',
      )}
    >
      {start && side('start', start)}
      {end && side('end', end)}
    </div>
  );
}
