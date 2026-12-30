import { StrictMode, useCallback, useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createHashRouter, Route, RouterProvider, Routes, useLocation, useNavigate, useParams } from 'react-router-dom';
import { ArrowLeft } from 'lucide-react';
import { InboxPage } from '../../src/components/workbench/InboxPage';
import { SearchPage } from '../../src/components/workbench/SearchPage';
import { ApiProvider, type InboxSession } from '../../src/context/ApiContext';
import { WorkbenchInboxContext } from '../../src/context/WorkbenchInboxContext';
import { InstanceAuthorizationContext } from '../../src/context/InstanceAuthorizationContext';
import { ToastContext } from '../../src/context/ToastContext';
import { WindowManagerContext, type WindowManagerValue } from '../../src/context/WindowManagerContext';
import { OWNER_INSTANCE_CAPABILITIES } from '../../src/lib/sessionInfo';
import { APP_SHELL_SCROLL_ID } from '../../src/lib/mobileProjectsListMemory';
import { installNavigationMotion } from '../../src/lib/navigationMotion';
import '../../src/i18n';
import '../../src/index.css';

const noop = () => {};
const activateFeed = () => noop;
const makeRow = (id: number): InboxSession => ({
  session_id: `session-${id}`, title: `Conversation ${id}`, scope_id: null,
  project_id: 'fixture', project_name: 'Regression', last_activity_at: '2026-09-06T00:00:00Z',
  last_message_author: 'agent',
  summary: { text: `Completed review ${id}` },
  preview_message_id: `msg_${id}`,
  preview_text: `Completed review ${id}.\nThe conversation is ready to read.`,
  preview_at: null, unread_count: 1, unread: true,
});
const history = Array.from({ length: 90 }, (_, index) => makeRow(index + 1));
const params = new URLSearchParams(window.location.search);
const delay = Number(params.get('delay') ?? 0);

function Chat({ markRead, addActivity }: { markRead: (id: string) => Promise<boolean>; addActivity: () => void }) {
  const { sessionId } = useParams();
  const navigate = useNavigate();
  useEffect(() => {
    void markRead(sessionId!);
  }, [markRead, sessionId]);
  return <div className="flex h-full flex-col gap-4 p-4" data-testid="chat-detail">
    <button type="button" aria-label="Back" className="size-10" onClick={() => navigate(-1)}><ArrowLeft /></button>
    <div>{sessionId}</div>
    <button type="button" onClick={addActivity}>New activity</button>
    <button type="button" onClick={() => navigate('/inbox')}>New Inbox entry</button>
    <button type="button" onClick={() => navigate('/chat/session-2')}>Another conversation</button>
  </div>;
}

export function Fixture() {
  const navigate = useNavigate();
  const location = useLocation();
  const chat = location.pathname.startsWith('/chat/');
  const [sessions, setSessions] = useState(history.slice(0, 60));
  const [unread, setUnread] = useState(Object.fromEntries(history.map((row) => [row.session_id, 1])));
  const [markedUnread, setMarkedUnread] = useState<ReadonlySet<string>>(() => new Set());
  const markRead = useCallback(async (id: string) => {
    if (delay > 0) await new Promise((resolve) => setTimeout(resolve, delay));
    setUnread((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
    setMarkedUnread((prev) => {
      if (!prev.has(id)) return prev;
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
    return true;
  }, []);
  const markUnread = useCallback(async (id: string) => {
    if (delay > 0) await new Promise((resolve) => setTimeout(resolve, delay));
    setUnread((prev) => ({ ...prev, [id]: Math.max(prev[id] ?? 0, 1) }));
    setMarkedUnread((prev) => new Set(prev).add(id));
    return true;
  }, []);
  const addActivity = () => {
    setSessions((prev) => prev.some((row) => row.session_id === 'session-100') ? prev : [makeRow(100), ...prev]);
    setUnread((prev) => ({ ...prev, 'session-100': 1 }));
  };
  // A live reply in a conversation lower down: it moves to the top with its new
  // preview and one more unread (the motion spec drives this).
  useEffect(() => {
    (window as unknown as { inboxFixture: unknown }).inboxFixture = {
      reply: (id: number) => {
        setSessions((prev) => {
          const row = prev.find((item) => item.session_id === `session-${id}`) ?? makeRow(id);
          // The row carries its new count, as the server's ``inbox.session.updated`` does.
          return [{ ...row, summary: { text: `A new reply in ${id}` }, preview_text: `A new reply in ${id}.`, unread_count: row.unread_count + 1 }, ...prev.filter((item) => item !== row)];
        });
        setUnread((prev) => ({ ...prev, [`session-${id}`]: (prev[`session-${id}`] ?? 0) + 1 }));
      },
    };
  }, []);
  return <WorkbenchInboxContext.Provider value={{
    inboxSessions: sessions, unreadBySession: unread, markedUnread, totalUnread: Object.keys(unread).length,
    unreadSessions: Object.keys(unread).length,
    badgeTotal: Object.keys(unread).length,
    nextCursor: sessions.length < 90 ? 'next' : null,
    feedStatus: 'loaded',
    loading: false, loadingMore: false, refresh: async () => {},
    loadMore: async () => { setSessions(history); }, markRead, markUnread, markAllRead: () => { setUnread({}); setMarkedUnread(new Set()); }, commitMarkAllRead: () => {}, activateFeed,
  }}>
    <div className="flex h-dvh flex-col overflow-hidden bg-background text-foreground md:block md:h-auto md:overflow-visible">
      {!chat && <header className="h-16 shrink-0 border-b border-border px-4 py-5 md:hidden">Inbox</header>}
      <main id={APP_SHELL_SCROLL_ID} className={chat
        ? 'min-h-0 flex-1 overflow-hidden md:overflow-visible'
        : 'min-h-0 flex-1 overflow-y-auto pb-[88px] md:overflow-visible md:pb-0'}>
        <div className={chat ? 'h-full' : 'px-4 py-5 md:px-10 md:py-8'}>
          <Routes>
            <Route path="/inbox" element={<InboxPage onOpenSearch={() => { void navigate('/search', { flushSync: true }); }} />} />
            <Route path="/chat/:sessionId" element={<Chat markRead={markRead} addActivity={addActivity} />} />
            <Route path="/search" element={<SearchPage />} />
          </Routes>
        </div>
      </main>
    </div>
  </WorkbenchInboxContext.Provider>;
}

// Match production: a data router hosting descendant declarative routes.
const router = createHashRouter([{ path: '*', element: <Fixture /> }]);
// `?motion` runs the production navigation motion (docs/plans/web-ui-motion.md M5) on this router.
if (params.has('motion')) installNavigationMotion(router);

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <InstanceAuthorizationContext.Provider value={{
      remote: false, instanceKind: null, instanceRole: 'owner',
      capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_read_instance: false },
    }}>
      <ToastContext.Provider value={{ showToast: noop }}><ApiProvider>
        <WindowManagerContext.Provider value={{ focusedId: null, focusCanvas: noop } as WindowManagerValue}>
          <RouterProvider router={router} />
        </WindowManagerContext.Provider>
      </ApiProvider></ToastContext.Provider>
    </InstanceAuthorizationContext.Provider>
  </StrictMode>,
);
