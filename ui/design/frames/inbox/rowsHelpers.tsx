import { Popover, PopoverAnchor } from '@/components/ui/popover';
import { InboxHoverPopover } from '@/components/workbench/InboxHoverPopover';
import { useWorkbenchInbox } from '@/context/WorkbenchInboxContext';

/** Plain drawing wrapper for the sidebar Inbox hover popover frame (reads shell Inbox fixtures). */
export function PeekFrame() {
  const inbox = useWorkbenchInbox();
  return (
    <Popover open>
      <PopoverAnchor className="absolute left-0 top-4 size-px" />
      <InboxHoverPopover
        sessions={inbox.inboxSessions}
        unreadBySession={inbox.unreadBySession}
        unreadSessions={inbox.unreadSessions}
        totalUnread={inbox.totalUnread}
        canMarkRead
        feedStatus={inbox.feedStatus}
        onRetry={() => void inbox.refresh()}
        onItemClick={() => {}}
        onMarkAllRead={() => inbox.markAllRead()}
        onMouseEnter={() => {}}
        onMouseLeave={() => {}}
      />
    </Popover>
  );
}
