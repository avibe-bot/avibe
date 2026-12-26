import { useCallback, useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { Popover, PopoverAnchor } from '@/components/ui/popover';
import { InboxHoverPopover } from '@/components/workbench/InboxHoverPopover';
import { NotificationPreferencesContext } from '@/context/NotificationPreferencesContext';
import { useToast } from '@/context/ToastContext';
import { WorkbenchInboxContext, useWorkbenchInbox } from '@/context/WorkbenchInboxContext';
import {
  projectDisplayedUnread,
  startOrJoinMarkAllHold,
  type HeldMarkAll,
} from '@/lib/inboxMarkAllHold';
import {
  DEFAULT_NOTIFICATION_PREFERENCES,
  badgeTotal as loudUnread,
  unreadByCategory,
  type NotificationPreferences,
} from '@/lib/notificationPreferences';

import { demoBots } from '../../shell/fixtures';

const botSessionIds = new Set(demoBots.map((bot) => bot.session_id));

/** Supplies notification preferences (when a frame mutes Sessions) and interactive Mark all read + Undo
 *  using the shipped projection and ToastProvider, while keeping DesignShell's synchronous fixtures. */
export function FrameInboxWrapper({
  muted,
  children,
}: {
  muted?: Partial<NotificationPreferences>;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const base = useWorkbenchInbox();
  const { showToast } = useToast();
  const [prefs, setPrefs] = useState<NotificationPreferences>({ ...DEFAULT_NOTIFICATION_PREFERENCES, ...muted });
  const [held, setHeld] = useState<HeldMarkAll | null>(null);

  const updatePrefs = useCallback(async (patch: Partial<NotificationPreferences>) => {
    setPrefs((prev) => ({ ...prev, ...patch }));
    return true;
  }, []);

  const markAllRead = useCallback(() => {
    const previewIds = new Map(base.inboxSessions.map((s) => [s.session_id, s.preview_message_id ?? undefined]));
    const next = startOrJoinMarkAllHold(held, (held?.token ?? 0) + 1, base.unreadBySession, previewIds);
    if (!next) return;
    setHeld(next);
    showToast(
      t('workbench.inbox.allMarkedRead'),
      'success',
      {
        label: t('common.undo'),
        onClick: () => setHeld(null),
      },
      { durationMs: 6000 },
    );
  }, [base.inboxSessions, base.unreadBySession, held, showToast, t]);

  const effectiveUnread = useMemo(
    () => projectDisplayedUnread(base.unreadBySession, held),
    [base.unreadBySession, held],
  );
  const effectiveSessions = useMemo(
    () =>
      base.inboxSessions.map((session) => {
        const count = effectiveUnread[session.session_id] ?? 0;
        return { ...session, unread_count: count, unread: count > 0 };
      }),
    [base.inboxSessions, effectiveUnread],
  );
  const counts = Object.values(effectiveUnread);
  const totalUnread = counts.reduce((sum, n) => sum + n, 0);
  const unreadSessions = counts.filter((n) => n > 0).length;
  const badgeTotal = loudUnread(unreadByCategory(effectiveUnread, botSessionIds), prefs);

  const inbox = useMemo(
    () => ({
      ...base,
      inboxSessions: effectiveSessions,
      unreadBySession: effectiveUnread,
      totalUnread,
      badgeTotal,
      unreadSessions,
      markAllRead,
    }),
    [badgeTotal, base, effectiveSessions, effectiveUnread, markAllRead, totalUnread, unreadSessions],
  );

  const notifCtx = useMemo(
    () => ({ preferences: prefs, loaded: true, update: updatePrefs }),
    [prefs, updatePrefs],
  );

  return (
    <NotificationPreferencesContext.Provider value={notifCtx}>
      <WorkbenchInboxContext.Provider value={inbox}>
        {children}
      </WorkbenchInboxContext.Provider>
    </NotificationPreferencesContext.Provider>
  );
}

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
        onMarkAllRead={() => inbox.markAllRead?.()}
        onMouseEnter={() => {}}
        onMouseLeave={() => {}}
      />
    </Popover>
  );
}
