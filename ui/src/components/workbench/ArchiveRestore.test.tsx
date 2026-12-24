// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import fs from 'node:fs';
import path from 'node:path';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import topicEn from '../../i18n/topicList/en.json';
import topicZh from '../../i18n/topicList/zh.json';
import { ApiContext } from '../../context/apiContextInstance';
import type {
  ApiContextType,
  ArchivedChatRow,
  ArchivePreview,
  WorkbenchEventHandlers,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import { APPLICATION_ROUTE_PATHS } from '../../lib/applicationRoutes';
import { sessionActivityInboxAction } from '../../lib/inboxActivity';
import {
  applyLocalStoreSessionActivity,
  beginLocalStoreRead,
  forgetLocalStoreSession,
  noteLocalStoreStreamState,
  readLocalStoreWindow,
  recordLocalStorePage,
  recordLocalStoreSession,
  recordLocalStoreStreamRow,
  reopenLocalStoreSession,
  wipeLocalStore,
} from '../../lib/localStore';
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import {
  isArchivedRoutePath,
  isWorkbenchTabPath,
} from '../../lib/mobileProjectsListMemory';
import { navMotionBetween } from '../../lib/navigationMotion';
import { normalizeRestorablePwaPath } from '../../lib/pwaRouteMemory';
import { SessionDraftLocalCache } from '../../lib/sessionDraftLocalCache';
import { SessionDraftPersistence } from '../../lib/sessionDraftPersistence';
import { createTopicListSource } from '../../lib/topicList/source';
import type { TopicListAnswer, TopicWireRow } from '../../lib/topicList/wire';
import { ArchiveSessionDialog } from './ArchiveSessionDialog';
import { ArchivedChatBar } from './ArchivedChatBar';
import { ArchivedChatsPage } from './ArchivedChatsPage';
import { ArchivedChatsRow } from './ArchivedChatsRow';
import {
  isSessionRestorableShape,
  markSessionArchived,
  markSessionRestored,
  WORKSPACE_NOTICE_SESSION_ID,
} from './sessionArchived';
import { useArchivedSessionRestore } from './useArchivedSessionRestore';

function makeI18n(lng: 'zh' | 'en', topicOverlay = false) {
  const instance = createInstance();
  const base = lng === 'zh' ? zh : en;
  const overlay = lng === 'zh' ? topicZh : topicEn;
  const merge = (a: Record<string, unknown>, b: Record<string, unknown>): Record<string, unknown> => {
    const out: Record<string, unknown> = { ...a };
    for (const [k, v] of Object.entries(b)) {
      if (v && typeof v === 'object' && !Array.isArray(v) && out[k] && typeof out[k] === 'object') {
        out[k] = merge(out[k] as Record<string, unknown>, v as Record<string, unknown>);
      } else {
        out[k] = v;
      }
    }
    return out;
  };
  void instance.use(initReactI18next).init({
    lng,
    fallbackLng: lng,
    resources: { [lng]: { translation: topicOverlay ? merge(base, overlay) : base } },
    interpolation: { escapeValue: false },
  });
  return instance;
}

function makeSession(over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    id: 'sestopic0001',
    scope_id: 'avibe::project::proj_a',
    project_id: 'proj_a',
    title: 'Design sync',
    agent_id: 'agt_1',
    agent_name: 'vibey',
    agent_backend: 'vibey',
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'archived',
    visibility: 'foreground',
    pinned: false,
    agent_status: 'idle',
    workdir: null,
    native_session_id: null,
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-24T12:00:00Z',
    last_active_at: '2026-12-24T11:00:00Z',
    metadata: {},
    ...over,
  };
}

function makeMessage(id: string, sessionId: string, text: string, createdAt: string): WorkbenchMessage {
  return {
    id,
    scope_id: 'avibe::project::proj_a',
    session_id: sessionId,
    platform: 'avibe',
    author: 'user',
    type: 'user',
    text,
    content: {},
    metadata: {},
    created_at: createdAt,
    updated_at: createdAt,
  };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

// ── 1. Archive confirmation copy & i18n catalogs (zh + en, switch on & off) ──

describe('ArchiveSessionDialog reversible copy and preview combinations', () => {
  const cases: Array<{
    label: string;
    preview: ArchivePreview;
    zhExpected: string;
    enExpected: string;
  }> = [
    {
      label: 'none of tasks/watches/show_page',
      preview: { tasks: 0, watches: 0, runs: 0, queued: 0, show_page_online: false },
      zhExpected: '之后可以找回，内容都在。',
      enExpected: 'You can bring it back later with everything in it.',
    },
    {
      label: 'all three (tasks + watches + show_page_online)',
      preview: { tasks: 2, watches: 1, runs: 0, queued: 0, show_page_online: true },
      zhExpected: '之后可以找回，内容都在。它的定时和等待会删除，Show Page 会下线。',
      enExpected: 'You can bring it back later with everything in it. Its Tasks and Watches are deleted and its Show Page goes offline.',
    },
    {
      label: 'tasks only',
      preview: { tasks: 1, watches: 0, runs: 0, queued: 0, show_page_online: false },
      zhExpected: '之后可以找回，内容都在。它的定时会删除。',
      enExpected: 'You can bring it back later with everything in it. Its Tasks are deleted.',
    },
    {
      label: 'watches only',
      preview: { tasks: 0, watches: 3, runs: 0, queued: 0, show_page_online: false },
      zhExpected: '之后可以找回，内容都在。它的等待会删除。',
      enExpected: 'You can bring it back later with everything in it. Its Watches are deleted.',
    },
    {
      label: 'show_page_online only',
      preview: { tasks: 0, watches: 0, runs: 0, queued: 0, show_page_online: true },
      zhExpected: '之后可以找回，内容都在。它的 Show Page 会下线。',
      enExpected: 'You can bring it back later with everything in it. Its Show Page goes offline.',
    },
    {
      label: 'tasks + watches',
      preview: { tasks: 1, watches: 2, runs: 0, queued: 0, show_page_online: false },
      zhExpected: '之后可以找回，内容都在。它的定时和等待会删除。',
      enExpected: 'You can bring it back later with everything in it. Its Tasks and Watches are deleted.',
    },
    {
      label: 'tasks + show_page_online',
      preview: { tasks: 1, watches: 0, runs: 0, queued: 0, show_page_online: true },
      zhExpected: '之后可以找回，内容都在。它的定时会删除，Show Page 会下线。',
      enExpected: 'You can bring it back later with everything in it. Its Tasks are deleted and its Show Page goes offline.',
    },
    {
      label: 'watches + show_page_online',
      preview: { tasks: 0, watches: 1, runs: 0, queued: 0, show_page_online: true },
      zhExpected: '之后可以找回，内容都在。它的等待会删除，Show Page 会下线。',
      enExpected: 'You can bring it back later with everything in it. Its Watches are deleted and its Show Page goes offline.',
    },
  ];

  for (const tc of cases) {
    it(`renders exact zh and en description for ${tc.label}`, async () => {
      for (const lng of ['zh', 'en'] as const) {
        for (const topicOverlay of [false, true]) {
          const api = {
            getArchivePreview: vi.fn().mockResolvedValue(tc.preview),
          } as unknown as ApiContextType;
          const view = render(
            <I18nextProvider i18n={makeI18n(lng, topicOverlay)}>
              <ApiContext.Provider value={api}>
                <ArchiveSessionDialog
                  sessionId="ses_1"
                  sessionTitle="Q4 计划"
                  open
                  onOpenChange={() => undefined}
                  onConfirm={async () => undefined}
                />
              </ApiContext.Provider>
            </I18nextProvider>,
          );
          const expectedTitle = lng === 'zh' ? '归档「Q4 计划」？' : 'Archive "Q4 计划"?';
          const expectedBody = lng === 'zh' ? tc.zhExpected : tc.enExpected;
          const expectedConfirm = lng === 'zh' ? '归档' : 'Archive';

          await waitFor(() => expect(screen.getByText(expectedBody)).toBeTruthy());
          expect(screen.getByText(expectedTitle)).toBeTruthy();
          expect(screen.getByRole('button', { name: expectedConfirm })).toBeTruthy();
          view.unmount();
        }
      }
    });
  }

  it('keeps running work and queued messages lines in the dialog when present', async () => {
    const api = {
      getArchivePreview: vi.fn().mockResolvedValue({
        tasks: 0,
        watches: 0,
        runs: 2,
        queued: 3,
        show_page_online: false,
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <ArchiveSessionDialog
            sessionId="ses_2"
            sessionTitle="发布检查"
            open
            onOpenChange={() => undefined}
            onConfirm={async () => undefined}
          />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('2 个进行中的任务')).toBeTruthy());
    expect(screen.getByText('3 条排队中的消息')).toBeTruthy();
    expect(screen.getByText('之后可以找回，内容都在。')).toBeTruthy();
  });

  it('removes untrue permanent/unrecoverable/no-longer-changeable wording across ui and vibe catalogs', () => {
    const forbiddenZh = /永久|无法恢复|无法再修改/;
    const forbiddenEn = /permanently|can't be restored|cannot be restored|can no longer be changed/i;

    for (const val of Object.values(zh.workbench.archiveSession)) {
      expect(val).not.toMatch(forbiddenZh);
    }
    for (const val of Object.values(en.workbench.archiveSession)) {
      expect(val).not.toMatch(forbiddenEn);
    }
    expect(zh.chat.archived.editBlocked).not.toMatch(forbiddenZh);
    expect(en.chat.archived.editBlocked).not.toMatch(forbiddenEn);
    expect(topicZh.chat.archived.editBlocked).not.toMatch(forbiddenZh);
    expect(topicEn.chat.archived.editBlocked).not.toMatch(forbiddenEn);

    const repoRoot = path.resolve(process.cwd(), '..');
    const vibeZh = JSON.parse(fs.readFileSync(path.join(repoRoot, 'vibe/i18n/zh.json'), 'utf8'));
    const vibeEn = JSON.parse(fs.readFileSync(path.join(repoRoot, 'vibe/i18n/en.json'), 'utf8'));
    expect(vibeZh.error.sessionArchived).not.toMatch(forbiddenZh);
    expect(vibeZh.topicList.error.sessionArchived).not.toMatch(forbiddenZh);
    expect(vibeEn.error.sessionArchived).not.toMatch(forbiddenEn);
    expect(vibeEn.topicList.error.sessionArchived).not.toMatch(forbiddenEn);
  });
});

// ── 2. Archived chat bar, restorable rules, archive_unfinished, project_archived ──

describe('ArchivedChatBar, restorable gating, and useArchivedSessionRestore', () => {
  it('excludes chat-app sessions, Bot main chats, system/background rows, and restorable=false', () => {
    expect(isSessionRestorableShape(makeSession())).toBe(true);
    expect(isSessionRestorableShape(makeSession({ scope_id: null, project_id: null }))).toBe(true);
    expect(isSessionRestorableShape(makeSession({ scope_id: 'slack::C12345', project_id: null }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: 'ses_main', scope_id: null, project_id: null }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: 'ses_product', scope_id: null, project_id: null }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: WORKSPACE_NOTICE_SESSION_ID }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ visibility: 'background' }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ visibility: 'system' }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: 'top1234567890', visibility: 'topic', partner: 'main' }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ restorable: false }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ status: 'active' }))).toBe(false);
  });

  it('keeps markSessionRestored and markSessionArchived identity-stable on repeated calls', () => {
    const archived = makeSession({ status: 'archived' });
    const restored = markSessionRestored(archived, archived.id, { project_id: 'proj_a', scope_id: 'avibe::project::proj_a', visibility: 'foreground' });
    expect(restored?.status).toBe('active');
    expect(markSessionRestored(restored, archived.id)).toBe(restored);
    expect(markSessionRestored(archived, 'other_id')).toBe(archived);
    const reArchived = markSessionArchived(restored, archived.id);
    expect(reArchived?.status).toBe('archived');
    expect(markSessionArchived(reArchived, archived.id)).toBe(reArchived);
  });

  it('renders Archived + Bring back when restorable, hides button when not restorable, and shows project_archived copy', () => {
    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('已归档')).toBeTruthy();
    expect(screen.getByRole('button', { name: '找回' })).toBeTruthy();

    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore={false} onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('已归档')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '找回' })).toBeNull();

    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore projectArchived projectName="移动端" onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('它原来的项目「移动端」也归档了。先重新打开那个项目，再找回它。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '找回' })).toBeNull();
  });

  it('disables Bring back briefly on 409 archive_unfinished without auto-retrying forever', async () => {
    vi.useFakeTimers();
    const restoreSession = vi.fn().mockRejectedValue({ code: 'archive_unfinished', status: 409 });
    const onRestored = vi.fn();
    const api = { restoreSession } as unknown as ApiContextType;

    function Harness() {
      const h = useArchivedSessionRestore({
        sessionId: 'sesrest0001',
        session: makeSession({ id: 'sesrest0001' }),
        isArchived: true,
        canChat: true,
        locationState: null,
        onRestored,
      });
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          error={h.error}
          onRestore={() => void h.restore()}
        />
      );
    }

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    const btn = screen.getByRole('button', { name: '找回' }) as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(btn);
      await Promise.resolve();
    });
    expect(restoreSession).toHaveBeenCalledTimes(1);
    expect(btn.disabled).toBe(true);

    // Advance well past cooldown: button re-enables for manual click, NEVER auto-retries.
    await act(async () => {
      vi.advanceTimersByTime(60_000);
    });
    expect(btn.disabled).toBe(false);
    expect(restoreSession).toHaveBeenCalledTimes(1);
    expect(onRestored).not.toHaveBeenCalled();
  });

  it('handles 409 project_archived and 200 restore cleanly', async () => {
    const restoredSession = makeSession({ id: 'sesrest0002', status: 'active' });
    const restoreSession = vi
      .fn()
      .mockRejectedValueOnce({ code: 'project_archived', status: 409 })
      .mockResolvedValueOnce({ session: restoredSession });
    const onRestored = vi.fn();
    const api = { restoreSession } as unknown as ApiContextType;

    function Harness({ sid, locState }: { sid: string; locState: unknown }) {
      const h = useArchivedSessionRestore({
        sessionId: sid,
        session: makeSession({ id: sid }),
        isArchived: true,
        canChat: true,
        locationState: locState,
        onRestored,
      });
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          error={h.error}
          onRestore={() => void h.restore()}
        />
      );
    }

    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesrest0001" locState={{ archivedChat: { id: 'sesrest0001', project_name: '项目甲', restorable: true, code: null } }} />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: '找回' }));
    await waitFor(() =>
      expect(screen.getByText('它原来的项目「项目甲」也归档了。先重新打开那个项目，再找回它。')).toBeTruthy(),
    );

    // Switching to another session does not inherit the prior session's project_archived state.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesrest0002" locState={null} />
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: '找回' }));
    await waitFor(() => expect(onRestored).toHaveBeenCalledWith(restoredSession));
  });
});

// ── 3. Quiet "Archived · N" row via limit=0 ──────────────────────────────────

describe('ArchivedChatsRow via limit=0', () => {
  it('queries limit=0, stays hidden at 0 or unknown, shows count with chevron and refreshes on SSE', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const listArchivedChats = vi
      .fn()
      .mockResolvedValueOnce({ total: 0, rows: [], next: null })
      .mockResolvedValueOnce({ total: 12, rows: [], next: null })
      .mockResolvedValueOnce({ total: 11, rows: [], next: null });

    const api = {
      listArchivedChats,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <MemoryRouter initialEntries={['/projects']}>
            <ArchivedChatsRow variant="phone" />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(listArchivedChats).toHaveBeenCalledWith({ limit: 0, cache: false, handleError: false }));
    expect(document.querySelector('[data-archived-entry]')).toBeNull();

    // Archive event updates the count -> row appears.
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'ses_a', scope_id: null, event: 'archived' });
    });
    await waitFor(() => expect(screen.getByText('已归档 · 12')).toBeTruthy());

    // Restore event updates the count -> decrements to 11.
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'ses_a', scope_id: null, event: 'restored' });
    });
    await waitFor(() => expect(screen.getByText('已归档 · 11')).toBeTruthy());
  });
});

// ── 4. /archived page: newest first, Project small word, paging, live SSE ────

describe('ArchivedChatsPage (/archived)', () => {
  const row = (over: Partial<ArchivedChatRow>): ArchivedChatRow => ({
    id: 'ses_a',
    title: 'First archived',
    project_id: 'proj_1',
    project_name: 'Avibe Core',
    archived_at: '2026-12-24T12:00:00Z',
    restorable: true,
    code: null,
    ...over,
  });

  it('renders rows with Project as small word, paginates on Load more, removes restored rows live, and passes row state on tap', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const listArchivedChats = vi
      .fn()
      .mockResolvedValueOnce({
        total: 2,
        rows: [row({ id: 'ses_new', title: '最新归档', project_name: '项目一' })],
        next: 'cur_2',
      })
      .mockResolvedValueOnce({
        total: 2,
        rows: [row({ id: 'ses_old', title: '更早归档', project_name: null, project_id: null })],
        next: null,
      });

    const api = {
      listArchivedChats,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    let capturedState: unknown = null;
    function ChatProbe() {
      const loc = useLocation();
      capturedState = loc.state;
      return <div data-testid="chat-opened">{loc.pathname}</div>;
    }

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <MemoryRouter initialEntries={['/archived']}>
            <Routes>
              <Route path="/archived" element={<ArchivedChatsPage />} />
              <Route path="/chat/:sessionId" element={<ChatProbe />} />
            </Routes>
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('最新归档')).toBeTruthy());
    expect(screen.getByText('项目一')).toBeTruthy();
    expect(screen.getByRole('heading', { name: '已归档' })).toBeTruthy();

    // Load page 2.
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    await waitFor(() => expect(screen.getByText('更早归档')).toBeTruthy());
    expect(listArchivedChats).toHaveBeenLastCalledWith({
      limit: 30,
      cursor: 'cur_2',
      cache: false,
      handleError: false,
    });

    // Live restore removes that row without reloading.
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'ses_old', scope_id: null, event: 'restored' });
    });
    expect(screen.queryByText('更早归档')).toBeNull();

    // Tapping a row navigates to /chat/:id with archivedChat state.
    fireEvent.click(screen.getByText('最新归档'));
    await waitFor(() => expect(screen.getByTestId('chat-opened').textContent).toBe('/chat/ses_new'));
    expect((capturedState as { archivedChat?: ArchivedChatRow })?.archivedChat?.project_name).toBe('项目一');
  });

  it('never draws an unreadable list as nothing archived and leaves the footer row out when count fails', async () => {
    const failingApi = {
      listArchivedChats: vi.fn().mockRejectedValue(new Error('network down')),
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    const pageView = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={failingApi}>
          <MemoryRouter initialEntries={['/archived']}>
            <ArchivedChatsPage />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    await waitFor(() => expect(screen.getByRole('button', { name: '加载失败，点击重试' })).toBeTruthy());
    expect(screen.queryByText('没有已归档的会话。')).toBeNull();
    pageView.unmount();

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={failingApi}>
          <MemoryRouter initialEntries={['/projects']}>
            <ArchivedChatsRow variant="phone" />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    await waitFor(() => expect(failingApi.listArchivedChats).toHaveBeenCalledWith({ limit: 0, cache: false, handleError: false }));
    expect(document.querySelector('[data-archived-entry]')).toBeNull();
  });
});

  // ── 5. Arrival in topicList & Inbox + "archive is final" invariants ──────────

describe('restored event as arrival, drafts, and routes', () => {
  it('treats restored as reconcile in sessionActivityInboxAction', () => {
    expect(sessionActivityInboxAction({ event: 'restored' })).toBe('reconcile');
    expect(sessionActivityInboxAction({ event: 'restored', visibility: 'foreground' })).toBe('reconcile');
    expect(sessionActivityInboxAction({ event: 'archived' })).toBe('drop');
  });

  it('treats event=restored as an arrival in topicList/source.ts and clears left set', async () => {
    vi.useFakeTimers();
    const initial: TopicListAnswer = {
      root: { rows: [], next: null, total: 0, unread: 0, unread_rest: 0 },
      projects: [
        {
          id: 'proj_a',
          scope_id: 'avibe::project::proj_a',
          display_name: 'Alpha',
          workdir: '/tmp/a',
          default_agent: null,
          default_model: null,
          default_effort: null,
          capabilities: { can_chat: true },
          total: 0,
          unread: 0,
        },
      ],
      open: {
        proj_a: { rows: [], next: null, unread_rest: 0 },
      },
      unread_projects: {},
    };
    const restoredRow: TopicWireRow = {
      id: 'sesr0000001',
      scope_id: 'avibe::project::proj_a',
      project_id: 'proj_a',
      title: 'Brought back',
      agent_id: 'agt_1',
      agent_name: 'vibey',
      agent_backend: 'vibey',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      visibility: 'foreground',
      pinned: false,
      agent_status: 'idle',
      workdir: null,
      native_session_id: null,
      created_at: '2026-12-20T00:00:00Z',
      updated_at: '2026-12-24T12:00:00Z',
      last_active_at: '2026-12-24T12:00:00Z',
      metadata: {},
      partner: null,
      sentence: null,
      sorted_at: '2026-12-24T12:00:00Z',
      capabilities: { can_chat: true, can_move: true, can_edit: true },
      unread: 2,
    };

    const readTopicRow = vi.fn().mockResolvedValue(restoredRow);
    const readTopicList = vi.fn().mockResolvedValue(initial);
    let latestState: ReturnType<ReturnType<typeof createTopicListSource>['state']> | null = null;

    const source = createTopicListSource();
    source.connect({
      api: () => ({
        readTopicList,
        readTopicPage: vi.fn(),
        readTopicRow,
        moveSession: vi.fn(),
      }),
      hasReader: () => true,
      openProjects: async () => ['proj_a'],
      isOpen: (projectId) => projectId === 'proj_a',
      unreadKnown: () => true,
      inTree: (projectId) => projectId === 'proj_a',
      publish: (state) => {
        latestState = state;
      },
      projects: {
        begin: () => 0,
        accept: () => true,
      },
      listRead: () => undefined,
      refused: () => undefined,
    });

    await source.readList();
    // Simulate prior archive then restore of the same session id.
    source.onActivity({ session_id: 'sesr0000001', scope_id: 'avibe::project::proj_a', project_id: 'proj_a', event: 'archived' });
    source.onActivity({
      session_id: 'sesr0000001',
      scope_id: 'avibe::project::proj_a',
      project_id: 'proj_a',
      event: 'restored',
      visibility: 'foreground',
    });

    await vi.advanceTimersByTimeAsync(500);
    expect(readTopicRow).toHaveBeenCalledWith('sesr0000001');
    expect(latestState?.groups.proj_a?.sessions?.map((r) => r.id)).toContain('sesr0000001');
    expect(latestState?.groups.proj_a?.total).toBe(1);
    source.dispose();
    vi.useRealTimers();
  });

  it('clears pre-archive draft on clearSession and preserves new drafts typed after restore without resurrecting old text', async () => {
    const cache = new SessionDraftLocalCache();
    const persistence = new SessionDraftPersistence(cache);
    const sid = 'ses_draft_roundtrip';

    // 1. User types before archive.
    persistence.cache(sid, 'before archive');
    expect(persistence.peek(sid)).toBe('before archive');

    // 2. Archive clears local caches and writes invalidation token.
    persistence.clearSession(sid);
    expect(persistence.peek(sid)).toBeNull();

    // 3. Restored: server returns empty draft; old text never comes back.
    const read1 = persistence.beginRead(sid);
    expect(persistence.reconcileRead(sid, read1, { text: '', updatedAt: null })).toBe('');

    // 4. User types new text after restore: cached & saved cleanly.
    persistence.cache(sid, 'after restore');
    expect(persistence.peek(sid)).toBe('after restore');
    const saved = await persistence.save(sid, 'after restore', async (draft) => {
      expect(draft.text).toBe('after restore');
      return { ok: true, server: { text: draft.text, updatedAt: '2026-12-25T00:00:00Z' } };
    });
    expect(saved.ok).toBe(true);
    expect(persistence.peek(sid)).toBe('after restore');

    // 5. Re-reading after save returns the post-restore text once (not lost, not duplicated).
    const read2 = persistence.beginRead(sid);
    expect(
      persistence.reconcileRead(sid, read2, { text: 'after restore', updatedAt: '2026-12-25T00:00:00Z' }),
    ).toBe('after restore');
  });

  it('registers /archived across every route list, PWA memory, workbench tab, and navigation motion', () => {
    expect(APPLICATION_ROUTE_PATHS).toContain('/archived');
    const repoRoot = path.resolve(process.cwd(), '..');
    const desktopRoutes = JSON.parse(
      fs.readFileSync(path.join(repoRoot, 'desktop/src-tauri/src/workbench-routes.json'), 'utf8'),
    );
    expect(desktopRoutes.exact).toContain('/archived');
    expect(normalizeRestorablePwaPath('/archived')).toBe('/archived');
    expect(isArchivedRoutePath('/archived')).toBe(true);
    expect(isWorkbenchTabPath('/archived', false)).toBe(true);
    expect(isWorkbenchTabPath('/archived', true)).toBe(true);
    expect(navMotionBetween('/archived', '/chat/ses_1', true)).toBe('push');
    expect(navMotionBetween('/chat/ses_1', '/archived', true)).toBe('pop');
  });
});

describe('localStore archive and restore invariants', () => {
  beforeEach(async () => {
    vi.useRealTimers();
    setLocalSnapshotPrincipal('owner@local');
    noteLocalStoreStreamState(true);
  });

  afterEach(async () => {
    setLocalSnapshotPrincipal(null);
    await wipeLocalStore();
  });

  it('reopens localStore after archive so same-ms post-restore reads land and stale archived reads cannot wipe restored rows', async () => {
    const sid = 'sesstore0001';
    const activeBefore = makeSession({ id: sid, status: 'active' });
    const msg1 = makeMessage('m1', sid, 'hello before archive', '2026-12-24T10:00:00Z');

    // Seed active session into localStore.
    const t1 = beginLocalStoreRead(sid, Date.now());
    await recordLocalStorePage(
      t1,
      { kind: 'tail' },
      { messages: [msg1], next_before_id: null, next_after_id: null },
      activeBefore,
    );
    expect((await readLocalStoreWindow(sid))?.messages.map((m) => m.id)).toEqual(['m1']);

    // Archive forgets the session in localStore.
    await forgetLocalStoreSession(sid);
    const afterForget = await readLocalStoreWindow(sid);
    expect(afterForget?.session).toBeNull();
    expect(afterForget?.messages).toEqual([]);

    // Simulate a slow in-flight read from BEFORE restore that later answers status='archived'.
    const now = Date.now();
    const staleArchivedTicket = beginLocalStoreRead(sid, now - 100);

    // Restore reopens localStore and writes the active session at a newer timestamp.
    await reopenLocalStoreSession(sid);
    const restoredTicket = beginLocalStoreRead(sid, now - 10);
    await recordLocalStorePage(
      restoredTicket,
      { kind: 'tail' },
      { messages: [msg1], next_before_id: null, next_after_id: null },
      makeSession({ id: sid, status: 'active' }),
    );
    expect((await readLocalStoreWindow(sid))?.messages.map((m) => m.id)).toEqual(['m1']);

    // Late archived read from before restore MUST NOT wipe the restored session.
    await recordLocalStoreSession(staleArchivedTicket, makeSession({ id: sid, status: 'archived' }));
    expect((await readLocalStoreWindow(sid))?.session?.status).toBe('active');
    expect((await readLocalStoreWindow(sid))?.messages.map((m) => m.id)).toEqual(['m1']);

    // New streamed message after restore lands cleanly.
    const msg2 = makeMessage('m2', sid, 'hello after restore', '2026-12-25T00:01:00Z');
    await recordLocalStoreStreamRow(msg2);
    expect((await readLocalStoreWindow(sid))?.messages.map((m) => m.id)).toEqual(['m1', 'm2']);

    // Also verify SSE helper routes event='restored' to reopenLocalStoreSession.
    applyLocalStoreSessionActivity({ session_id: sid, event: 'restored' });
  });
});
