import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, NavLink, useLocation, useNavigate } from 'react-router-dom';
import { ChevronDown, Inbox } from 'lucide-react';
import clsx from 'clsx';
import type { LucideIcon } from 'lucide-react';

import { visibleAbilityEntries } from '../../lib/abilityEntries';
import { isSettingsEntryPath, useSettingsOverlayOrigin } from '../../lib/settingsOverlay';
import { useSidebarSectionOpen } from '../../lib/sidebarSectionsMemory';
import { useRouteSurfaceActive } from '../../lib/routeSurfaceActivity';

import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { usePendingVaultRequestsList } from '../../context/PendingVaultRequestsContext';
import { usePendingDeviceRequestsList } from '../../context/PendingDeviceRequestsContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import type { InboxSession } from '../../context/ApiContext';
import { Popover, PopoverAnchor } from '../ui/popover';
import { BotStrip } from './bots/BotStrip';
import { InboxHoverPopover } from './InboxHoverPopover';
import { useChatPrefetch } from './useChatPrefetch';
import { useQuietTodoCount } from './todo/useQuietTodoCount';
import { SidebarTopics } from './topics/SidebarTopics';
import logoImg from '../../assets/logo.png';

// One capability row, in the approved compact treatment: a 13px medium label
// behind a 16px icon on a rounded-lg row, with mint reserved for the selected
// state. The mint and foreground opacities are the approved reference's own and
// already follow the theme; they are not interchangeable with the nav tokens.
const SidebarNavRow: React.FC<{
  to: string;
  active: boolean;
  icon: LucideIcon;
  label: string;
}> = memo(({ to, active, icon: Icon, label }) => (
  <Link
    to={to}
    aria-current={active ? 'page' : undefined}
    className={clsx(
      'group flex items-center gap-2.5 rounded-lg border px-3 py-2 text-[13px] font-medium transition-colors',
      active
        ? 'border-(--nav-selected-border) bg-(--nav-selected-bg) text-foreground'
        : 'border-transparent text-muted hover:bg-wash hover:text-foreground',
    )}
  >
    <Icon
      className={clsx(
        'size-4 shrink-0',
        active ? 'text-mint-ink' : 'text-muted group-hover:text-foreground',
      )}
    />
    <span className="truncate">{label}</span>
  </Link>
));
SidebarNavRow.displayName = 'SidebarNavRow';

const countLabel = (count: number) => (count > 99 ? '99+' : String(count));

// Isolated Inbox trigger + hover popover so hovering the Inbox icon or receiving
// pending request updates never re-renders the topic list below it.
const SidebarInboxControl: React.FC<{
  canChat: boolean;
  surfaceActive: boolean;
}> = memo(({ canChat, surfaceActive }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const {
    totalUnread,
    badgeTotal,
    unreadLoaded,
    unreadSessions,
    inboxSessions,
    firstLetters,
    loading: inboxLoading,
    feedStatus: inboxFeedStatus,
    refresh: refreshInbox,
    markRead,
    markUnread,
    markAllRead,
    unreadBySession,
    categoryBySession,
    markedUnread,
  } = useWorkbenchInbox({
    feed: surfaceActive,
  });
  // Warm the conversations the reader is most likely to open next.
  useChatPrefetch(inboxSessions, surfaceActive && !inboxLoading, unreadBySession);
  const [popoverOpen, setPopoverOpen] = useState(false);
  const closeTimer = useRef<number | null>(null);

  // Small open/close delays so the popover doesn't flicker as the cursor
  // brushes through the inbox row on its way somewhere else, and survives
  // the gap between the row and the popover body.
  const openPopover = () => {
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
      closeTimer.current = null;
    }
    setPopoverOpen(true);
  };
  const queueClose = () => {
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
    }
    closeTimer.current = window.setTimeout(() => {
      setPopoverOpen(false);
      closeTimer.current = null;
    }, 180);
  };
  useEffect(() => {
    return () => {
      if (closeTimer.current !== null) window.clearTimeout(closeTimer.current);
    };
  }, []);

  const onItemClick = (session: InboxSession) => {
    setPopoverOpen(false);
    navigate(`/chat/${encodeURIComponent(session.session_id)}`);
  };

  const onMarkAllRead = () => {
    markAllRead();
  };

  // The number counts only categories whose notifications are on; unread that
  // is all in muted categories shows as a grey dot instead, so it is there to
  // find but asks for nothing (docs/plans/workbench-refinements.md §1).
  // A Vault request waiting on the reader counts too, whatever the switches: it blocks an Agent until
  // answered (ui/design: inbox/approvals/desktop).
  const { requests: pendingVaultRequests } = usePendingVaultRequestsList();
  const { requests: pendingDeviceRequests } = usePendingDeviceRequestsList();
  const waitingRequests = pendingVaultRequests.length + pendingDeviceRequests.length;
  const badgeCount = badgeTotal + waitingRequests;
  const badge = useMemo(() => {
    if (badgeCount <= 0) return null;
    return countLabel(badgeCount);
  }, [badgeCount]);
  const quietUnread = !badge && totalUnread > 0;
  const { urgent, open: openTodos } = useQuietTodoCount({ badge: badgeCount, totalUnread, unreadLoaded });

  return (
    <Popover open={popoverOpen} onOpenChange={(open) => { if (!open) setPopoverOpen(false); }}>
      <PopoverAnchor asChild>
        <div className="ml-auto shrink-0" onMouseEnter={openPopover} onMouseLeave={queueClose}>
          <NavLink
            to="/inbox"
            aria-label={
              waitingRequests > 0
                ? badgeTotal > 0
                  ? t('workbench.inbox.navUnreadAndRequests', {
                    count: badgeTotal,
                    requests: t('workbench.inbox.pendingRequestCount', { count: waitingRequests }),
                  })
                  : t('workbench.inbox.navRequests', { count: waitingRequests })
                : badge
                ? t('workbench.inbox.navUnread', { count: badgeTotal })
                : quietUnread
                  ? t('workbench.inbox.navQuiet')
                  : urgent > 0
                    ? t('workbench.inbox.navTodos', { count: urgent })
                    : t('workbench.nav.inbox')
            }
            title={t('workbench.nav.inbox')}
            className={({ isActive }) =>
              clsx(
                'group relative grid size-8 place-items-center rounded-lg border transition-colors',
                // Cyan active state — mint is reserved
                // for sessions / projects so the two reads stay distinct.
                isActive
                  ? 'border-cyan/40 bg-cyan-soft'
                  : 'border-transparent hover:bg-wash',
              )
            }
          >
            {({ isActive }) => (
              <>
                {/* Cyan is what unread means here, so the counter colours the
                    icon on any route — not only while Inbox is the open one. With
                    nothing unread it rests in the capability rows' quiet icon colour,
                    and hovering brings it to the foreground as before; muted unread
                    keeps the foreground ink beside its grey dot. */}
                <Inbox className={clsx('size-[18px]', badge || isActive ? 'text-cyan-ink' : quietUnread ? 'text-foreground' : 'text-muted group-hover:text-foreground')} />
                {badge ? (
                  <span className="absolute -right-1 -top-1 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-cyan px-1 font-mono text-[9px] font-bold text-accent-foreground">
                    {badge}
                  </span>
                ) : quietUnread ? (
                  <span
                    aria-hidden="true"
                    className="absolute right-0.5 top-0.5 size-[7px] rounded-full bg-muted ring-2 ring-[var(--sidebar-background)]"
                  />
                ) : urgent > 0 ? (
                  // The unread pill's shape, place and figures without its colour (filled is new, empty is waiting): the
                  // icon keeps its resting ink. ui/design: inbox/todo-count/desk-todos
                  <span
                    data-inbox-todo-count=""
                    className="absolute -right-1 -top-1 inline-flex h-4 min-w-4 items-center justify-center rounded-full border border-muted/60 bg-[var(--sidebar-background)] px-1 font-mono text-[9px] font-bold text-foreground"
                  >
                    {countLabel(urgent)}
                  </span>
                ) : null}
              </>
            )}
          </NavLink>
        </div>
      </PopoverAnchor>
      {popoverOpen && (
        <InboxHoverPopover
          sessions={inboxSessions}
          firstLetters={firstLetters}
          unreadBySession={unreadBySession}
          categoryBySession={categoryBySession}
          markedUnread={markedUnread}
          unreadSessions={unreadSessions}
          totalUnread={totalUnread}
          pendingRequests={waitingRequests}
          todoCount={openTodos}
          canMarkRead={canChat}
          feedStatus={inboxFeedStatus}
          onRetry={() => void refreshInbox()}
          onItemClick={onItemClick}
          onMarkRead={(id) => void markRead(id)}
          onMarkUnread={markUnread ? (id) => void markUnread(id) : undefined}
          onMarkAllRead={onMarkAllRead}
          onMouseEnter={openPopover}
          onMouseLeave={queueClose}
          onClose={() => setPopoverOpen(false)}
        />
      )}
    </Popover>
  );
});
SidebarInboxControl.displayName = 'SidebarInboxControl';

export const WorkbenchSidebar: React.FC<{ onOpenSearch?: () => void }> = memo(({ onOpenSearch }) => {
  const { t } = useTranslation();
  const location = useLocation();
  // Settings lies over the page it was opened from, whose entry stays lit.
  const settingsOverlayOrigin = useSettingsOverlayOrigin(location);
  const surfacePathname =
    isSettingsEntryPath(location.pathname) && settingsOverlayOrigin
      ? settingsOverlayOrigin.location.pathname
      : location.pathname;
  const surfaceActive = useRouteSurfaceActive();
  const { capabilities } = useInstanceAuthorization();
  const canChat = capabilities.can_chat;
  const capabilityNav = useMemo(
    () => visibleAbilityEntries(capabilities),
    [capabilities],
  );
  const { unreadBySession } = useWorkbenchInbox({ feed: false });
  const [capabilitiesOpen, setCapabilitiesOpen] = useSidebarSectionOpen('capabilities');

  // Fill the sidebar column and cap its height so the topic list (and only the
  // topic list) scrolls; the brand row, Inbox and Capabilities stay pinned. The
  // Inbox hover popover stays OUT of any overflow box below, so it is never clipped.
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2.5">
      {/* Brand row — the whole brand opens the new-conversation home. The
          mark keeps the approved chip treatment (32px, mint hairline over a
          mint well, resting glow that strengthens on hover) inside this
          sidebar's own padding, so the adjustable width still governs the
          column. The Inbox is the icon at the row's right end (docs/plans/bots.md
          D5): hover opens the same floating popover, a click the full Inbox. At
          zero unread there is no badge node at all and the icon stays
          uncoloured; both reads come from the same real counter. */}
      <div className="flex shrink-0 items-center gap-2 pb-1.5">
        <Link
          to="/"
          className="group flex min-w-0 items-center gap-2.5 rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {/* Decorative: the link's accessible name is the localized brand text
              beside it, so naming the image too would read the destination twice. */}
          <img
            src={logoImg}
            alt=""
            aria-hidden="true"
            className="size-8 shrink-0 rounded-lg border border-mint/35 bg-mint/[0.08] object-cover shadow-mark-sm-mint transition-shadow group-hover:shadow-mark-md-mint"
          />
          <div className="min-w-0 leading-tight">
            <div className="truncate text-[13px] font-semibold text-foreground">{t('appShell.title')}</div>
            <div className="truncate text-[11px] text-muted">{t('appShell.subtitle')}</div>
          </div>
        </Link>
        <SidebarInboxControl canChat={canChat} surfaceActive={surfaceActive} />
      </div>

      <BotStrip unreadBySession={unreadBySession} />

      {capabilityNav.length > 0 && (
        <div className="flex shrink-0 flex-col gap-1.5">
          <button
            type="button"
            className="group flex items-center gap-1 px-1 font-mono text-[10px] font-bold uppercase tracking-[0.18em] text-muted transition-colors hover:text-foreground"
            aria-expanded={capabilitiesOpen}
            aria-controls="workbench-capability-nav"
            onClick={() => setCapabilitiesOpen(!capabilitiesOpen)}
          >
            <span className="flex-1 text-left">{t('nav.capabilities')}</span>
            <ChevronDown className={clsx('size-3.5 shrink-0 transition-transform', !capabilitiesOpen && '-rotate-90')} />
          </button>
          {capabilitiesOpen && (
            <nav id="workbench-capability-nav" className="flex flex-col gap-0.5">
              {capabilityNav.map((entry) => (
                <SidebarNavRow
                  key={entry.id}
                  to={entry.to}
                  active={entry.matchesPath(surfacePathname)}
                  icon={entry.icon}
                  label={t(entry.labelKey)}
                />
              ))}
            </nav>
          )}
        </div>
      )}

      <SidebarTopics onOpenSearch={onOpenSearch} />
    </div>
  );
});
WorkbenchSidebar.displayName = 'WorkbenchSidebar';

// Re-export for tests / future inbox-specific UIs.
export { InboxHoverPopover };
