// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import React from 'react';
import fs from 'node:fs';
import path from 'node:path';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { Link, MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import topicEn from '../../i18n/topicList/en.json';
import topicZh from '../../i18n/topicList/zh.json';
import { ApiProvider } from '../../context/ApiContext';
import { ApiContext } from '../../context/apiContextInstance';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { DockProvider } from '../../context/DockProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { WindowManagerProvider } from '../../context/WindowManagerProvider';
import { useWorkbenchProjectsTree, type WorkbenchProjectsTree } from '../../context/WorkbenchProjectsContext';
import { WorkbenchProjectsProvider } from '../../context/WorkbenchProjectsProvider';
import type {
  ApiContextType,
  ArchivedChatRow,
  ArchivePreview,
  WorkbenchEventHandlers,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import type { Bot } from '../../lib/bots';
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
  appShellScrollElement,
  clearMobileProjectsListSnapshot,
  holdArchivedForChatReturn,
  isArchivedRoutePath,
  isWorkbenchTabPath,
  readArchivedLoadedCount,
} from '../../lib/mobileProjectsListMemory';
import { navMotionBetween } from '../../lib/navigationMotion';
import { normalizeRestorablePwaPath } from '../../lib/pwaRouteMemory';
import { SessionDraftLocalCache } from '../../lib/sessionDraftLocalCache';
import { SessionDraftPersistence } from '../../lib/sessionDraftPersistence';
import { createTopicListSource } from '../../lib/topicList/source';
import type { TopicListAnswer, TopicWireRow } from '../../lib/topicList/wire';
import { StandaloneAppRoute } from '../apps/StandaloneAppRoute';
import { ArchiveSessionDialog } from './ArchiveSessionDialog';
import { ArchivedChatBar } from './ArchivedChatBar';
import { ArchivedChatsPage } from './ArchivedChatsPage';
import { ArchivedChatsRow } from './ArchivedChatsRow';
import { Composer } from './Composer';
import {
  isSessionRestorableAfterArchive,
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
  vi.restoreAllMocks();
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

  it('removes untrue permanent/unrecoverable/no-longer-changeable wording across reversible ui and vibe catalogs', () => {
    const forbiddenZh = /永久|无法恢复|无法再修改/;
    const forbiddenEn = /permanently|can't be restored|cannot be restored|can no longer be changed/i;

    for (const [key, val] of Object.entries(zh.workbench.archiveSession)) {
      if (key === 'permanent') continue;
      expect(val).not.toMatch(forbiddenZh);
    }
    for (const [key, val] of Object.entries(en.workbench.archiveSession)) {
      if (key === 'permanent') continue;
      expect(val).not.toMatch(forbiddenEn);
    }
    expect(zh.chat.archived.editBlockedReversible).not.toMatch(forbiddenZh);
    expect(en.chat.archived.editBlockedReversible).not.toMatch(forbiddenEn);

    const repoRoot = path.resolve(process.cwd(), '..');
    const vibeZh = JSON.parse(fs.readFileSync(path.join(repoRoot, 'vibe/i18n/zh.json'), 'utf8'));
    const vibeEn = JSON.parse(fs.readFileSync(path.join(repoRoot, 'vibe/i18n/en.json'), 'utf8'));
    expect(vibeZh.error.sessionArchived).not.toMatch(forbiddenZh);
    expect(vibeZh.topicList.error.sessionArchived).not.toMatch(forbiddenZh);
    expect(vibeEn.error.sessionArchived).not.toMatch(forbiddenEn);
    expect(vibeEn.topicList.error.sessionArchived).not.toMatch(forbiddenEn);
  });

  it('keeps the shipped permanent archive wording for non-restorable sessions (e.g. background) using the same predicate', async () => {
    const backgroundSession = makeSession({ status: 'active', visibility: 'background' });
    const foregroundSession = makeSession({ status: 'active', visibility: 'foreground' });
    const partnerTopic = makeSession({ id: 'top1234567890', status: 'active', visibility: 'topic', partner: 'product' });

    expect(isSessionRestorableAfterArchive(backgroundSession)).toBe(false);
    expect(isSessionRestorableAfterArchive(foregroundSession)).toBe(true);
    expect(isSessionRestorableAfterArchive(partnerTopic)).toBe(true);

    const api = {
      getArchivePreview: vi.fn().mockResolvedValue({
        tasks: 1,
        watches: 0,
        runs: 0,
        queued: 0,
        show_page_online: false,
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <ArchiveSessionDialog
            sessionId={backgroundSession.id}
            sessionTitle="后台作业"
            restorable={isSessionRestorableAfterArchive(backgroundSession)}
            open
            onOpenChange={() => undefined}
            onConfirm={async () => undefined}
          />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('1 个定时任务')).toBeTruthy());
    expect(screen.getByText('永久归档此会话？')).toBeTruthy();
    expect(screen.getByText('会话「后台作业」将被永久归档，且无法恢复。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '永久归档' })).toBeTruthy();
    expect(screen.queryByText(/之后可以找回/)).toBeNull();
  });
});

// ── 2. Archived chat bar, restorable rules, archive_unfinished, project_archived ──

describe('ArchivedChatBar, restorable gating, and useArchivedSessionRestore', () => {
  it('allows foreground chats and partner topics, and excludes chat-app, Bot main, background/system, and restorable=false', () => {
    expect(isSessionRestorableShape(makeSession())).toBe(true);
    expect(isSessionRestorableShape(makeSession({ scope_id: null, project_id: null }))).toBe(true);
    expect(isSessionRestorableShape(makeSession({ id: 'top1234567890', visibility: 'topic', partner: 'product' }))).toBe(true);
    expect(isSessionRestorableShape(makeSession({ id: 'top1234567891', scope_id: null, project_id: null, visibility: 'topic', partner: 'removed' }))).toBe(true);
    expect(isSessionRestorableShape(makeSession({ scope_id: 'slack::C12345', project_id: null }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: 'ses_main', scope_id: null, project_id: null }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: 'ses_product', scope_id: null, project_id: null }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ id: WORKSPACE_NOTICE_SESSION_ID }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ visibility: 'background' }))).toBe(false);
    expect(isSessionRestorableShape(makeSession({ visibility: 'system' }))).toBe(false);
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

  it('renders Archived + Bring back when restorable, keeps button beside project_archived, and renders refusal copy for refused/notFound/archiveUnfinished', () => {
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

    // Finding 1: button stays beside the project_archived sentence so user can retry after reopening the Project.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore projectArchived projectName="移动端" onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('它原来的项目「移动端」也归档了。先重新打开那个项目，再找回它。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '找回' })).toBeTruthy();

    // Finding 10: archive_unfinished copy while button is disabled.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore archiveUnfinished onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('它还在收尾，过一会儿再点。')).toBeTruthy();
    expect((screen.getByRole('button', { name: '找回' }) as HTMLButtonElement).disabled).toBe(true);

    // Finding 10: refused (forbidden / not_chat / reserved_session) replaces button with sentence.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore refused onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('这个会话不能找回。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '找回' })).toBeNull();

    // Finding 10: not_found replaces button with sentence.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ArchivedChatBar canRestore notFound onRestore={() => undefined} />
      </I18nextProvider>,
    );
    expect(screen.getByText('这个会话已经不在了。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '找回' })).toBeNull();
  });

  it('Finding 1: keeps Bring back beside project_archived row hint and lets a press outrank the stale hint', async () => {
    const restoredSession = makeSession({ id: 'sesproj0001', status: 'active' });
    const restoreSession = vi.fn().mockResolvedValue({ session: restoredSession });
    const onRestored = vi.fn();
    const api = { restoreSession } as unknown as ApiContextType;

    function Harness() {
      const h = useArchivedSessionRestore({
        sessionId: 'sesproj0001',
        session: makeSession({ id: 'sesproj0001' }),
        isArchived: true,
        canChat: true,
        locationState: {
          archivedChat: { id: 'sesproj0001', project_name: '项目甲', restorable: false, code: 'project_archived' },
        },
        onRestored,
      });
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          refused={h.refused}
          notFound={h.notFound}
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

    expect(screen.getByText('它原来的项目「项目甲」也归档了。先重新打开那个项目，再找回它。')).toBeTruthy();
    const btn = screen.getByRole('button', { name: '找回' }) as HTMLButtonElement;
    expect(btn.disabled).toBe(false);

    fireEvent.click(btn);
    await waitFor(() => expect(onRestored).toHaveBeenCalledWith(restoredSession));
    expect(restoreSession).toHaveBeenCalledWith('sesproj0001');
  });

  it('Finding 4a: clears hint-driven archive_unfinished immediately when markUnfinishedSettled runs (turn.end)', async () => {
    vi.useFakeTimers();
    const api = { restoreSession: vi.fn() } as unknown as ApiContextType;
    let settleFn: ((sid: string) => void) | null = null;

    function Harness() {
      const h = useArchivedSessionRestore({
        sessionId: 'seshint0001',
        session: makeSession({ id: 'seshint0001' }),
        isArchived: true,
        canChat: true,
        locationState: {
          archivedChat: { id: 'seshint0001', project_name: null, restorable: false, code: 'archive_unfinished' },
        },
        onRestored: () => undefined,
      });
      settleFn = h.markUnfinishedSettled;
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          refused={h.refused}
          notFound={h.notFound}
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
    expect(btn.disabled).toBe(true);
    expect(screen.getByText('它还在收尾，过一会儿再点。')).toBeTruthy();

    // turn.end settles before the 3s timer expires: button must unlock immediately.
    await act(async () => {
      settleFn?.('seshint0001');
    });
    expect(btn.disabled).toBe(false);
    expect(screen.queryByText('它还在收尾，过一会儿再点。')).toBeNull();
  });

  it('Finding 4b: switching away from chat A while restore is in flight does not leave a stuck spinner on return', async () => {
    let rejectRestore!: (err: unknown) => void;
    const restoreSession = vi.fn().mockImplementation(
      () => new Promise((_, reject) => { rejectRestore = reject; }),
    );
    const api = { restoreSession } as unknown as ApiContextType;

    function Harness({ sid }: { sid: string }) {
      const h = useArchivedSessionRestore({
        sessionId: sid,
        session: makeSession({ id: sid }),
        isArchived: true,
        canChat: true,
        locationState: null,
        onRestored: () => undefined,
      });
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          refused={h.refused}
          notFound={h.notFound}
          error={h.error}
          onRestore={() => void h.restore()}
        />
      );
    }

    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesswitch01" />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: '找回' }));
    expect((screen.getByRole('button', { name: '找回' }) as HTMLButtonElement).disabled).toBe(true);

    // Switch directly to chat B (reused ChatPage) while chat A's restore is in flight.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesswitch02" />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    // Chat A's restore fails while user is on chat B.
    await act(async () => {
      rejectRestore(new Error('network error'));
      await Promise.resolve();
    });

    // Returning to chat A must show a live enabled button, NOT a stuck disabled spinner.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesswitch01" />
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    const btnBack = screen.getByRole('button', { name: '找回' }) as HTMLButtonElement;
    expect(btnBack.disabled).toBe(false);
  });

  it('Finding B: visiting chat B where a turn ends does not leave chat A stuck grey on Back', async () => {
    vi.useFakeTimers();
    const api = { restoreSession: vi.fn() } as unknown as ApiContextType;
    let settleFn: ((sid: string) => void) | null = null;

    function Harness({ sid, locState }: { sid: string; locState: unknown }) {
      const h = useArchivedSessionRestore({
        sessionId: sid,
        session: makeSession({ id: sid }),
        isArchived: true,
        canChat: true,
        locationState: locState,
        onRestored: () => undefined,
      });
      settleFn = h.markUnfinishedSettled;
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          refused={h.refused}
          notFound={h.notFound}
          error={h.error}
          onRestore={() => void h.restore()}
        />
      );
    }

    const hintA = {
      archivedChat: { id: 'seschatA001', project_name: null, restorable: false, code: 'archive_unfinished' },
    };

    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="seschatA001" locState={hintA} />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    expect((screen.getByRole('button', { name: '找回' }) as HTMLButtonElement).disabled).toBe(true);

    // Go directly to chat B and have a turn end in B (writes B into the single state slot).
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="seschatB001" locState={null} />
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    await act(async () => {
      settleFn?.('seschatB001');
    });

    // Press Back to chat A (same archive_unfinished hint). After 3s cooldown, A must replace B's non-busy state and unlock.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <Harness sid="seschatA001" locState={hintA} />
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    expect((screen.getByRole('button', { name: '找回' }) as HTMLButtonElement).disabled).toBe(true);

    await act(async () => {
      vi.advanceTimersByTime(3_100);
    });
    expect((screen.getByRole('button', { name: '找回' }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText('它还在收尾，过一会儿再点。')).toBeNull();
  });

  it('Finding 10: renders refusal sentences for forbidden and not_found after pressing Bring back', async () => {
    const restoreSession = vi
      .fn()
      .mockRejectedValueOnce({ code: 'forbidden', status: 403 })
      .mockRejectedValueOnce({ code: 'not_found', status: 404 });
    const api = { restoreSession } as unknown as ApiContextType;

    function Harness({ sid }: { sid: string }) {
      const h = useArchivedSessionRestore({
        sessionId: sid,
        session: makeSession({ id: sid }),
        isArchived: true,
        canChat: true,
        locationState: null,
        onRestored: () => undefined,
      });
      return (
        <ArchivedChatBar
          canRestore={h.canRestore}
          restoring={h.restoring}
          archiveUnfinished={h.archiveUnfinished}
          projectArchived={h.projectArchived}
          projectName={h.projectName}
          refused={h.refused}
          notFound={h.notFound}
          error={h.error}
          onRestore={() => void h.restore()}
        />
      );
    }

    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh', true)}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesref0001" />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: '找回' }));
    await waitFor(() => expect(screen.getByText('这个对话不能找回。')).toBeTruthy());
    expect(screen.queryByRole('button', { name: '找回' })).toBeNull();

    rerender(
      <I18nextProvider i18n={makeI18n('zh', false)}>
        <ApiContext.Provider value={api}>
          <Harness sid="sesref0002" />
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: '找回' }));
    await waitFor(() => expect(screen.getByText('这个会话已经不在了。')).toBeTruthy());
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

  it('keeps a stable zero-height FlipList slot when flipId is set, drawing nothing at 0 and populating in place at >0', () => {
    const view = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/projects']}>
          <ArchivedChatsRow variant="sidebar" count={0} flipId="archived" />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const slot = document.querySelector<HTMLElement>('[data-flip-id="archived"]');
    expect(slot).toBeTruthy();
    expect(slot?.getAttribute('aria-hidden')).toBe('true');
    expect(slot?.className).toContain('h-0');
    expect(document.querySelector('[data-archived-entry]')).toBeNull();

    view.rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/projects']}>
          <ArchivedChatsRow variant="sidebar" count={2} flipId="archived" />
        </MemoryRouter>
      </I18nextProvider>,
    );

    // Same DOM element stays mounted so an in-flight FlipList glide is never interrupted.
    expect(document.querySelector('[data-flip-id="archived"]')).toBe(slot);
    expect(slot?.getAttribute('aria-hidden')).toBeNull();
    expect(slot?.className).not.toContain('h-0');
    expect(screen.getByText('已归档 · 2')).toBeTruthy();
  });

  it('Finding 11: keeps the last confirmed count when a later re-read fails, while clearing on authorization change', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const listArchivedChats = vi
      .fn()
      .mockResolvedValueOnce({ total: 90, rows: [], next: null })
      .mockRejectedValueOnce(new Error('503 database_migrating'))
      .mockRejectedValueOnce(new Error('403 forbidden'));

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

    await waitFor(() => expect(screen.getByText('已归档 · 90')).toBeTruthy());

    // Transient re-read failure keeps the last known count (90).
    await act(async () => {
      handlers?.onConnected?.();
      await Promise.resolve();
    });
    expect(screen.getByText('已归档 · 90')).toBeTruthy();

    // Authorization change clears the prior reader's count immediately.
    await act(async () => {
      handlers?.onAuthorizationChanged?.({});
      await Promise.resolve();
    });
    expect(document.querySelector('[data-archived-entry]')).toBeNull();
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

  it('draws a partner topic with its face and partner name + Project, and renders title alone when the partner was removed', async () => {
    const productBot: Bot = {
      handle: 'product',
      display_name: '产品伙伴',
      role: 'Product',
      avatar: { kind: 'preset', value: 'bot-a' },
      is_main: false,
      session_id: 'ses_product',
      agent_name: 'vibey',
      hide_details: false,
    };
    const botsState: BotsState = {
      enabled: true,
      canManage: true,
      bots: [productBot],
      loaded: true,
      listed: true,
      mainBot: null,
      limit: null,
      atLimit: false,
      statusBySession: {},
      botForSession: () => undefined,
      botForAgent: () => undefined,
      botForHandle: (h) => (h === 'product' ? productBot : undefined),
      displayName: (b) => b.display_name || b.handle,
      afterWrite: async () => undefined,
      holdOrder: () => () => undefined,
      setHideDetails: async () => false,
      openProfile: () => undefined,
      profileRequest: null,
      closeProfile: () => undefined,
    };

    const api = {
      listArchivedChats: vi.fn().mockResolvedValue({
        total: 3,
        rows: [
          row({ id: 'top_with_proj', title: '产品评审', project_name: '项目一', partner: 'product' }),
          row({ id: 'top_no_proj', title: '临时沟通', project_id: null, project_name: null, partner: 'product' }),
          row({ id: 'top_removed', title: '旧伙伴的话题', project_name: '项目一', partner: 'gone_bot' }),
        ],
        next: null,
      }),
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <BotsContext.Provider value={botsState}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </BotsContext.Provider>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('产品评审')).toBeTruthy());
    expect(screen.getByText('产品伙伴 · 项目一')).toBeTruthy();
    expect(screen.getByText('临时沟通')).toBeTruthy();
    expect(screen.getByText('产品伙伴')).toBeTruthy();

    // Removed partner: title alone, nothing invented (no raw handle, no face).
    const removedRow = document.querySelector('[data-archived-row="top_removed"]') as HTMLElement;
    expect(removedRow).not.toBeNull();
    expect(removedRow.textContent).toContain('旧伙伴的话题');
    expect(removedRow.textContent).not.toContain('gone_bot');
    expect(removedRow.querySelector('img, svg')).toBeNull();
  });

  it('offers inline Bring back on restorable ordinary chats and ended topics without navigating', async () => {
    let resolveRestore!: (value: unknown) => void;
    let handlers: WorkbenchEventHandlers | undefined;
    const restoreSession = vi.fn().mockImplementation(
      () => new Promise((resolve) => { resolveRestore = resolve; }),
    );
    const api = {
      listArchivedChats: vi.fn().mockResolvedValue({
        total: 3,
        rows: [
          row({ id: 'top_ended', title: '已结束话题', partner: 'product', restorable: true }),
          row({ id: 'ses_restorable', title: '普通归档', restorable: true }),
          row({ id: 'top_locked', title: '不可找回', restorable: false }),
        ],
        next: null,
      }),
      restoreSession,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <MemoryRouter initialEntries={['/archived']}>
            <Routes>
              <Route path="/archived" element={<ArchivedChatsPage />} />
              <Route path="/chat/:id" element={<div data-testid="navigated-chat">chat</div>} />
            </Routes>
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('已结束话题')).toBeTruthy());
    const topicRestoreBtn = document.querySelector<HTMLButtonElement>('[data-archived-restore="top_ended"]');
    const chatRestoreBtn = document.querySelector<HTMLButtonElement>('[data-archived-restore="ses_restorable"]');
    expect(topicRestoreBtn?.textContent).toContain('找回');
    expect(chatRestoreBtn?.textContent).toContain('找回');
    expect(topicRestoreBtn?.getAttribute('aria-labelledby')).toBeTruthy();
    const labelledIds = (topicRestoreBtn?.getAttribute('aria-labelledby') ?? '').split(' ');
    expect(labelledIds.map((id) => document.getElementById(id)?.textContent).join(' ')).toContain('已结束话题');
    expect(document.querySelector('[data-archived-restore="top_locked"]')).toBeNull();

    // Real server ordering: SSE `restored` removes the row before the POST answers.
    topicRestoreBtn!.focus();
    fireEvent.click(topicRestoreBtn!);
    await waitFor(() => expect(restoreSession).toHaveBeenCalledExactlyOnceWith('top_ended'));
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'top_ended', scope_id: null, event: 'restored' });
    });
    expect(screen.queryByText('已结束话题')).toBeNull();
    await act(async () => {
      resolveRestore({ session: { id: 'top_ended', status: 'active' } });
    });
    expect(screen.queryByTestId('navigated-chat')).toBeNull();
    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-archived-row="ses_restorable"]'));
    });
  });

  it('reloads /archived on terminal restore refusals, and keeps rows intact on generic network errors', async () => {
    const listArchivedChats = vi.fn().mockResolvedValue({
      total: 1,
      rows: [row({ id: 'top_refused', title: '话题一', partner: 'product', restorable: true })],
      next: null,
    });
    const restoreSession = vi
      .fn()
      .mockRejectedValueOnce(new Error('network'))
      .mockRejectedValueOnce(Object.assign(new Error('archived'), { code: 'project_archived' }));
    const api = {
      listArchivedChats,
      restoreSession,
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <MemoryRouter initialEntries={['/archived']}>
            <ArchivedChatsPage />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('话题一')).toBeTruthy());
    expect(listArchivedChats).toHaveBeenCalledTimes(1);

    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-archived-restore="top_refused"]')!);
    await waitFor(() => expect(restoreSession).toHaveBeenCalledTimes(1));
    expect(listArchivedChats).toHaveBeenCalledTimes(1);

    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-archived-restore="top_refused"]')!);
    await waitFor(() => expect(restoreSession).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(listArchivedChats).toHaveBeenCalledTimes(2));
  });

  it('Finding H: keeps the Project as small word while partner roster is not listed yet, and drops it once listed confirms removal', async () => {
    const baseBots: BotsState = {
      enabled: true,
      canManage: true,
      bots: [],
      loaded: false,
      listed: false,
      mainBot: null,
      limit: null,
      atLimit: false,
      statusBySession: {},
      botForSession: () => undefined,
      botForAgent: () => undefined,
      botForHandle: () => undefined,
      displayName: (b) => b.display_name || b.handle,
      afterWrite: async () => undefined,
      holdOrder: () => () => undefined,
      setHideDetails: async () => false,
      openProfile: () => undefined,
      profileRequest: null,
      closeProfile: () => undefined,
    };

    const api = {
      listArchivedChats: vi.fn().mockResolvedValue({
        total: 1,
        rows: [row({ id: 'top_pending_roster', title: '伙伴话题', project_name: '项目一', partner: 'product' })],
        next: null,
      }),
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <BotsContext.Provider value={baseBots}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </BotsContext.Provider>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    // Before the roster is listed, Project stands as the small word (not treated as removed).
    await waitFor(() => expect(screen.getByText('伙伴话题')).toBeTruthy());
    expect(screen.getByText('项目一')).toBeTruthy();

    // Once listed === true confirms the partner is gone, show title alone.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <BotsContext.Provider value={{ ...baseBots, loaded: true, listed: true }}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </BotsContext.Provider>
        </ApiContext.Provider>
      </I18nextProvider>,
    );
    expect(screen.queryByText('项目一')).toBeNull();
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

  it('Finding 2: keeps cursor and shows error + Load more retry when a second page returns a non-list body', async () => {
    const listArchivedChats = vi
      .fn()
      .mockResolvedValueOnce({
        total: 60,
        rows: [row({ id: 'ses_p1', title: '第一页' })],
        next: 'cur_page_2',
      })
      // Simulates a non-list JSON body (e.g. error payload).
      .mockResolvedValueOnce({ code: 'database_migrating' })
      .mockResolvedValueOnce({
        total: 60,
        rows: [row({ id: 'ses_p2', title: '第二页' })],
        next: null,
      });

    const api = {
      listArchivedChats,
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <MemoryRouter initialEntries={['/archived']}>
            <ArchivedChatsPage />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('第一页')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));

    // Non-list second page must show an error and KEEP the Load more button with the same cursor.
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('加载失败，点击重试'));
    const retryMore = screen.getByRole('button', { name: '加载更多' });
    fireEvent.click(retryMore);

    await waitFor(() => expect(screen.getByText('第二页')).toBeTruthy());
    expect(listArchivedChats).toHaveBeenNthCalledWith(3, {
      limit: 30,
      cursor: 'cur_page_2',
      cache: false,
      handleError: false,
    });
  });

  it('Finding 8a: restores saved scroll position AFTER rows land instead of clamping on the skeleton', async () => {
    clearMobileProjectsListSnapshot();
    const scroller = document.createElement('div');
    scroller.id = 'app-shell-scroll';
    scroller.scrollTop = 0;
    document.body.appendChild(scroller);
    try {
      holdArchivedForChatReturn(420);
      let resolveFirst!: (val: { total: number; rows: ArchivedChatRow[]; next: null }) => void;
      const api = {
        listArchivedChats: vi.fn().mockImplementation(
          () => new Promise((resolve) => { resolveFirst = resolve; }),
        ),
        connectWorkbenchEvents: vi.fn(() => () => undefined),
      } as unknown as ApiContextType;

      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      // While skeleton is showing, scroller is still at 0 and the saved scroll (420) is NOT overwritten.
      expect(appShellScrollElement()?.scrollTop).toBe(0);
      scroller.dispatchEvent(new Event('scroll'));

      await act(async () => {
        resolveFirst({ total: 1, rows: [row({ id: 'ses_scroll', title: '滚动回来' })], next: null });
        await Promise.resolve();
      });

      await waitFor(() => expect(screen.getByText('滚动回来')).toBeTruthy());
      expect(scroller.scrollTop).toBe(420);
    } finally {
      scroller.remove();
      clearMobileProjectsListSnapshot();
    }
  });

  it('Finding 8b: skips redundant initial onConnected fetch, preserves loaded count on reconnect, and windows rows', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const makeBatch = (prefix: string, count: number) =>
      Array.from({ length: count }, (_, i) => row({ id: `${prefix}_${i}`, title: `${prefix} ${i}` }));

    const page1 = makeBatch('p1', 30);
    const page2 = makeBatch('p2', 30);

    const listArchivedChats = vi
      .fn()
      // Initial page 1
      .mockResolvedValueOnce({ total: 60, rows: page1, next: 'c2' })
      // Manual loadMore page 2 -> 60 rows loaded
      .mockResolvedValueOnce({ total: 60, rows: page2, next: null })
      // True reconnect reload batches up to 60 in one call (or follows cursor if capped at 30)
      .mockResolvedValueOnce({ total: 60, rows: page1, next: 'c2' })
      .mockResolvedValueOnce({ total: 60, rows: page2, next: null });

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
          <MemoryRouter initialEntries={['/archived']}>
            <ArchivedChatsPage />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('p1 0')).toBeTruthy());
    // Cold-load SSE: initial state is 'connecting', so the first onConnected does NOT double-fetch.
    await act(async () => {
      handlers?.onConnectionState?.('connecting');
      handlers?.onConnected?.();
    });
    expect(listArchivedChats).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    await waitFor(() => expect(document.querySelector('[data-archived-loaded]')?.getAttribute('data-archived-loaded')).toBe('60'));
    // Windowing keeps mounted DOM rows bounded while all 60 rows remain loaded.
    expect(document.querySelectorAll('[data-archived-row]').length).toBeLessThan(60);

    // Second onConnected (true reconnect) preserves all 60 loaded rows.
    await act(async () => {
      handlers?.onConnected?.();
    });
    await waitFor(() => expect(listArchivedChats).toHaveBeenCalledTimes(4));
    expect(document.querySelector('[data-archived-loaded]')?.getAttribute('data-archived-loaded')).toBe('60');
  });

  it('Finding 12: a page read begun before a restored event does not bring the restored row back', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    let resolveInFlight!: (val: { total: number; rows: ArchivedChatRow[]; next: null }) => void;

    const api = {
      listArchivedChats: vi.fn().mockImplementation(
        () => new Promise((resolve) => { resolveInFlight = resolve; }),
      ),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ApiContext.Provider value={api}>
          <MemoryRouter initialEntries={['/archived']}>
            <ArchivedChatsPage />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    // While the initial page read is still in flight, ses_r arrives as restored.
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'ses_r', scope_id: null, event: 'restored' });
    });

    // Now the older read lands carrying both ses_r and ses_keep.
    await act(async () => {
      resolveInFlight({
        total: 2,
        rows: [
          row({ id: 'ses_r', title: '刚找回的会话' }),
          row({ id: 'ses_keep', title: '仍归档的会话' }),
        ],
        next: null,
      });
      await Promise.resolve();
    });

    await waitFor(() => expect(screen.getByText('仍归档的会话')).toBeTruthy());
    expect(screen.queryByText('刚找回的会话')).toBeNull();
  });

  it('Finding E: remembers loaded row count beside scroll position and fetches all remembered pages on Back from chat', async () => {
    clearMobileProjectsListSnapshot();
    const scroller = document.createElement('div');
    scroller.id = 'app-shell-scroll';
    scroller.scrollTop = 0;
    document.body.appendChild(scroller);
    try {
      const makeBatch = (prefix: string, count: number) =>
        Array.from({ length: count }, (_, i) => row({ id: `${prefix}_${i}`, title: `${prefix} ${i}` }));
      const page1 = makeBatch('ret1', 30);
      const page2 = makeBatch('ret2', 30);

      // Simulate returning from row 55: 60 rows were loaded and scroll was at 1200.
      holdArchivedForChatReturn(1200, 60);
      expect(readArchivedLoadedCount()).toBe(60);

      const listArchivedChats = vi
        .fn()
        .mockResolvedValueOnce({ total: 90, rows: page1, next: 'c2' })
        .mockResolvedValueOnce({ total: 90, rows: page2, next: 'c3' });

      const api = {
        listArchivedChats,
        connectWorkbenchEvents: vi.fn(() => () => undefined),
      } as unknown as ApiContextType;

      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      // Initial mount must fetch both pages (60 rows), restore scrollTop to 1200
      // synchronously when those rows commit, and window around the restored offset.
      let scrollWhenRowsLanded: number | null = null;
      await waitFor(() => {
        expect(document.querySelector('[data-archived-loaded]')?.getAttribute('data-archived-loaded')).toBe('60');
        scrollWhenRowsLanded ??= scroller.scrollTop;
      });
      expect(scrollWhenRowsLanded).toBe(1200);
      expect(scroller.scrollTop).toBe(1200);
      // Row near scrollTop 1200 (index ~20 at 58px stride) is mounted while far rows are windowed out.
      expect(screen.getByText('ret1 20')).toBeTruthy();
      expect(document.querySelectorAll('[data-archived-row]').length).toBeLessThan(60);
    } finally {
      scroller.remove();
      clearMobileProjectsListSnapshot();
    }
  });

  it('Finding F: blocks loadMore while a re-read is in flight and voids an earlier loadMore when a re-read starts', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    let resolveLoadMore!: (val: { total: number; rows: ArchivedChatRow[]; next: null }) => void;
    let resolveReload!: (val: { total: number; rows: ArchivedChatRow[]; next: string | null }) => void;

    const listArchivedChats = vi
      .fn()
      // Initial page 1
      .mockResolvedValueOnce({ total: 60, rows: [row({ id: 'ses_1', title: '初始一' })], next: 'old_c2' })
      // loadMore started before reconnect (deferred)
      .mockImplementationOnce(() => new Promise((resolve) => { resolveLoadMore = resolve; }))
      // Reconnect re-read (deferred)
      .mockImplementationOnce(() => new Promise((resolve) => { resolveReload = resolve; }));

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
          <MemoryRouter initialEntries={['/archived']}>
            <ArchivedChatsPage />
          </MemoryRouter>
        </ApiContext.Provider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(screen.getByText('初始一')).toBeTruthy());
    // Cold-load SSE ('connecting' -> first onConnected) does not trigger a duplicate fetch.
    await act(async () => {
      handlers?.onConnectionState?.('connecting');
      handlers?.onConnected?.();
    });
    expect(listArchivedChats).toHaveBeenCalledTimes(1);

    // Start loadMore on old cursor.
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    expect(listArchivedChats).toHaveBeenCalledTimes(2);

    // True reconnect (second onConnected) begins while loadMore is in flight -> Load more becomes disabled.
    await act(async () => {
      handlers?.onConnected?.();
    });
    expect(listArchivedChats).toHaveBeenCalledTimes(3);
    const loadMoreBtn = screen.getByRole('button', { name: '加载更多' }) as HTMLButtonElement;
    expect(loadMoreBtn.disabled).toBe(true);
    fireEvent.click(loadMoreBtn);
    expect(listArchivedChats).toHaveBeenCalledTimes(3);

    // The earlier loadMore now lands late — MUST be voided and NOT appended.
    await act(async () => {
      resolveLoadMore({ total: 60, rows: [row({ id: 'ses_stale_p2', title: '过期的第二页' })], next: null });
      await Promise.resolve();
    });
    expect(screen.queryByText('过期的第二页')).toBeNull();

    // Now the re-read lands with fresh page 1.
    await act(async () => {
      resolveReload({ total: 61, rows: [row({ id: 'ses_fresh', title: '新归档' })], next: 'new_c2' });
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByText('新归档')).toBeTruthy());
    expect(screen.queryByText('过期的第二页')).toBeNull();
  });

  it('passes #app-shell-scroll as ArchivedChatsPage IntersectionObserver root only while the shell scrolls, else null', async () => {
    const observedOptions: IntersectionObserverInit[] = [];
    const OrigIO = window.IntersectionObserver;
    class FakeIO {
      constructor(_cb: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        observedOptions.push(options ?? {});
      }
      observe() {}
      disconnect() {}
    }
    window.IntersectionObserver = FakeIO as unknown as typeof IntersectionObserver;

    const shell = document.createElement('main');
    shell.id = 'app-shell-scroll';
    document.body.appendChild(shell);

    const mountArchived = () => {
      const api = {
        listArchivedChats: vi.fn().mockResolvedValue({
          total: 60,
          rows: [row({ id: 'ses_arch_1', title: '归档条目' })],
          next: 'cursor_2',
        }),
        connectWorkbenchEvents: vi.fn(() => () => undefined),
      } as unknown as ApiContextType;
      return render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </ApiContext.Provider>
        </I18nextProvider>,
      );
    };

    try {
      shell.style.overflowY = 'visible';
      const desktop = mountArchived();
      await screen.findByText('归档条目');
      await waitFor(() => expect(observedOptions.length).toBeGreaterThan(0));
      expect(observedOptions.at(-1)).toEqual({ root: null, rootMargin: '200px 0px' });
      desktop.unmount();

      observedOptions.length = 0;
      shell.style.overflowY = 'auto';
      const phone = mountArchived();
      await screen.findByText('归档条目');
      await waitFor(() => expect(observedOptions.length).toBeGreaterThan(0));
      expect(observedOptions.at(-1)).toEqual({ root: shell, rootMargin: '200px 0px' });
      phone.unmount();
    } finally {
      shell.remove();
      window.IntersectionObserver = OrigIO;
    }
  });

  it('renders wide Vaults/Skills desktop frame with header count, 4-column single-line rows, and server-paged search states', async () => {
    clearMobileProjectsListSnapshot();
    const origMatchMedia = window.matchMedia;
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query.includes('min-width: 768px'),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));

    const productBot: Bot = {
      handle: 'product',
      display_name: '产品伙伴',
      role: 'Product',
      avatar: { kind: 'preset', value: 'bot-a' },
      is_main: false,
      session_id: 'ses_product',
      agent_name: 'vibey',
      hide_details: false,
    };
    const botsState: BotsState = {
      enabled: true,
      canManage: true,
      bots: [productBot],
      loaded: true,
      listed: true,
      mainBot: null,
      limit: null,
      atLimit: false,
      statusBySession: {},
      botForSession: () => undefined,
      botForAgent: () => undefined,
      botForHandle: (h) => (h === 'product' ? productBot : undefined),
      displayName: (b) => b.display_name || b.handle,
      afterWrite: async () => undefined,
      holdOrder: () => () => undefined,
      setHideDetails: async () => false,
      openProfile: () => undefined,
      profileRequest: null,
      closeProfile: () => undefined,
    };

    const listArchivedChats = vi.fn(async (params?: { q?: string | null }) => {
      const q = params?.q?.trim() ?? '';
      if (!q) {
        return {
          total: 2,
          rows: [
            row({ id: 'top_1', title: '发布节奏复盘', partner: 'product', project_name: 'Avibe Core', restorable: true }),
            row({ id: 'ses_2', title: '旧版本迁移方案', partner: null, project_name: 'Legacy', restorable: false }),
          ],
          next: null,
        };
      }
      if (q === '产品伙伴') {
        return {
          total: 1,
          rows: [row({ id: 'top_1', title: '发布节奏复盘', partner: 'product', project_name: 'Avibe Core', restorable: true })],
          next: null,
        };
      }
      if (q === 'error-case') {
        throw new Error('server down');
      }
      return { total: 0, rows: [], next: null };
    });

    const api = {
      listArchivedChats,
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    try {
      const view = render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <BotsContext.Provider value={botsState}>
              <MemoryRouter initialEntries={['/archived']}>
                <Routes>
                  <Route path="/archived" element={<ArchivedChatsPage />} />
                  <Route path="/chat/:id" element={<div data-testid="opened-chat">chat</div>} />
                </Routes>
              </MemoryRouter>
            </BotsContext.Provider>
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      // Desktop WorkbenchPageHeader renders h1 + count subtitle inside max-w-[1200px].
      await waitFor(() => expect(screen.getByRole('heading', { level: 1, name: '已归档' })).toBeTruthy());
      expect(screen.getByText('共 2 条')).toBeTruthy();
      expect(document.querySelector('[data-archived-page]')?.className).toContain('max-w-[1200px]');
      expect(screen.getByText('产品伙伴 · Avibe Core')).toBeTruthy();
      expect(document.querySelector('[data-archived-restore="top_1"]')).toBeTruthy();
      expect(document.querySelector('[data-archived-restore="ses_2"]')).toBeNull();

      // Search by partner name (Enter submits immediately) -> updates count and list.
      const input = screen.getByRole('textbox', { name: '搜索已归档会话' });
      fireEvent.change(input, { target: { value: '产品伙伴' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      await waitFor(() => expect(screen.getByText('找到 1 条')).toBeTruthy());
      expect(screen.queryByText('旧版本迁移方案')).toBeNull();
      expect(listArchivedChats).toHaveBeenLastCalledWith({
        limit: 30,
        q: '产品伙伴',
        cache: false,
        handleError: false,
      });

      // Nothing found state offers Clear search button.
      fireEvent.change(input, { target: { value: '无匹配' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      await waitFor(() => expect(screen.getByText('没有找到匹配的已归档会话。')).toBeTruthy());
      expect(screen.getByText('找到 0 条')).toBeTruthy();

      // Search error state clears stale rows and shows Retry.
      fireEvent.change(input, { target: { value: 'error-case' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      await waitFor(() => expect(screen.getByRole('button', { name: '加载失败，点击重试' })).toBeTruthy());
      expect(screen.queryByText('没有找到匹配的已归档会话。')).toBeNull();

      // Clearing search returns to the full archived list.
      fireEvent.change(input, { target: { value: '' } });
      await waitFor(() => expect(screen.getByText('共 2 条')).toBeTruthy());
      expect(screen.getByText('旧版本迁移方案')).toBeTruthy();

      // Opening a topic while searching saves the query and Back restores it.
      fireEvent.change(input, { target: { value: '产品伙伴' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      await waitFor(() => expect(screen.getByText('找到 1 条')).toBeTruthy());
      fireEvent.click(screen.getByText('发布节奏复盘'));
      await waitFor(() => expect(screen.getByTestId('opened-chat')).toBeTruthy());
      view.unmount();

      // Re-mount /archived without URL query -> remembered query is restored cleanly.
      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <BotsContext.Provider value={botsState}>
              <MemoryRouter initialEntries={['/archived']}>
                <ArchivedChatsPage />
              </MemoryRouter>
            </BotsContext.Provider>
          </ApiContext.Provider>
        </I18nextProvider>,
      );
      await waitFor(() => expect(screen.getByText('找到 1 条')).toBeTruthy());
      expect((screen.getByRole('textbox', { name: '搜索已归档会话' }) as HTMLInputElement).value).toBe('产品伙伴');
    } finally {
      window.matchMedia = origMatchMedia;
      clearMobileProjectsListSnapshot();
    }
  });

  it('windows a 200-row list to a bounded set of mounted DOM rows and slides the window on scroll', async () => {
    clearMobileProjectsListSnapshot();
    const scroller = document.createElement('div');
    scroller.id = 'app-shell-scroll';
    scroller.scrollTop = 0;
    document.body.appendChild(scroller);

    const manyRows = Array.from({ length: 200 }, (_, i) => row({ id: `row_${i}`, title: `归档项 ${i}` }));
    const api = {
      listArchivedChats: vi.fn().mockResolvedValue({ total: 200, rows: manyRows, next: null }),
      connectWorkbenchEvents: vi.fn(() => () => undefined),
    } as unknown as ApiContextType;

    try {
      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <MemoryRouter initialEntries={['/archived']}>
              <ArchivedChatsPage />
            </MemoryRouter>
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      await waitFor(() => expect(screen.getByText('归档项 0')).toBeTruthy());
      expect(document.querySelector('[data-archived-loaded]')?.getAttribute('data-archived-loaded')).toBe('200');
      const mountedAtTop = document.querySelectorAll('[data-archived-row]').length;
      expect(mountedAtTop).toBeGreaterThan(10);
      expect(mountedAtTop).toBeLessThan(50);
      expect(screen.queryByText('归档项 150')).toBeNull();
      expect(document.querySelector('[data-archived-spacer="bottom"]')).toBeTruthy();

      // Scroll down to row 150 (~8700px at 58px stride): row 150 mounts and row 0 unmounts.
      scroller.scrollTop = 150 * 58;
      await act(async () => {
        scroller.dispatchEvent(new Event('scroll'));
        await new Promise((r) => window.requestAnimationFrame(() => r(undefined)));
      });
      await waitFor(() => expect(screen.getByText('归档项 150')).toBeTruthy());
      expect(screen.queryByText('归档项 0')).toBeNull();
      expect(document.querySelector('[data-archived-spacer="top"]')).toBeTruthy();
      expect(document.querySelectorAll('[data-archived-row]').length).toBeLessThan(55);
    } finally {
      scroller.remove();
      clearMobileProjectsListSnapshot();
    }
  });

  it('handles narrow desktop folding, single-decrement header count, search transitions without false empty/white card, focus across 30->60 & scroll, IME blur, removed partner_name, and already-connected SSE reconnect', async () => {
    clearMobileProjectsListSnapshot();
    const origMatchMedia = window.matchMedia;
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query.includes('min-width: 768px'),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    const origClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth');
    let pageWidth = 440;
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get(this: HTMLElement) {
        return this.hasAttribute('data-archived-page') ? pageWidth : 0;
      },
    });

    let handlers: WorkbenchEventHandlers | null = null;
    let resolvePendingSearch: ((val: { total: number; rows: ArchivedChatRow[]; next: null }) => void) | null = null;
    let rejectPendingSearch: ((err: Error) => void) | null = null;
    const makeBatch = (prefix: string, count: number) =>
      Array.from({ length: count }, (_, i) =>
        row({
          id: `${prefix}_${i}`,
          title: `${prefix} ${i}`,
          partner: i === 0 ? 'retired_bot' : null,
          partner_name: i === 0 ? '调研伙伴' : null,
          project_name: i === 0 ? null : 'Avibe Core',
          restorable: true,
        }),
      );
    const batch1 = makeBatch('b1', 30);
    const batch2 = makeBatch('b2', 30);

    let serverTotal = 60;
    const listArchivedChats = vi.fn(async (params?: { cursor?: string | null; q?: string | null }) => {
      const q = params?.q?.trim() ?? '';
      if (q === 'empty') return { total: 0, rows: [], next: null };
      if (q === 'slow' || q === 'slow2') {
        return new Promise<{ total: number; rows: ArchivedChatRow[]; next: null }>((resolve, reject) => {
          resolvePendingSearch = resolve;
          rejectPendingSearch = reject;
        });
      }
      if (q === '中文合成') {
        return { total: 1, rows: [row({ id: 'ime_1', title: '中文合成命中', restorable: true })], next: null };
      }
      if (params?.cursor === 'c2') return { total: serverTotal, rows: batch2, next: null };
      return { total: serverTotal, rows: batch1, next: 'c2' };
    });
    const restoreSession = vi.fn(async () => {
      serverTotal -= 1;
      return { session: { id: 'b1_1', status: 'active' } };
    });
    const api = {
      listArchivedChats,
      restoreSession,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    const emptyBots: BotsState = {
      enabled: true,
      canManage: true,
      bots: [],
      loaded: true,
      listed: true,
      mainBot: null,
      limit: null,
      atLimit: false,
      statusBySession: {},
      botForSession: () => undefined,
      botForAgent: () => undefined,
      botForHandle: () => undefined,
      displayName: (b) => b.display_name || b.handle,
      afterWrite: async () => undefined,
      holdOrder: () => () => undefined,
      setHideDetails: async () => false,
      openProfile: () => undefined,
      profileRequest: null,
      closeProfile: () => undefined,
    };

    try {
      const view = render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <BotsContext.Provider value={emptyBots}>
              <MemoryRouter initialEntries={['/archived']}>
                <Link to="/archived">侧边栏已归档</Link>
                <ArchivedChatsPage />
              </MemoryRouter>
            </BotsContext.Provider>
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      await waitFor(() => expect(screen.getByText('b1 0')).toBeTruthy());
      // 1. Narrow desktop (440px content width): folds to compact two-line layout so titles keep full width.
      expect(document.querySelector('[data-archived-layout]')?.getAttribute('data-archived-layout')).toBe('compact');
      // Removed partner with known partner_name displays quiet muted name with no face.
      const retiredLink = document.querySelector<HTMLElement>('[data-archived-row="b1_0"]')!;
      expect(retiredLink.textContent).toContain('调研伙伴');
      expect(retiredLink.querySelector('img, svg')).toBeNull();
      expect(screen.getByText('共 60 条')).toBeTruthy();

      // 2. Already-connected shared SSE stream: first onConnected is a real reconnect and MUST reconcile.
      await act(async () => {
        handlers?.onConnectionState?.('connected');
      });
      const callsBeforeGap = listArchivedChats.mock.calls.length;
      await act(async () => {
        handlers?.onConnected?.();
      });
      await waitFor(() => expect(listArchivedChats.mock.calls.length).toBeGreaterThan(callsBeforeGap));

      // 3. Bring back + SSE restored for the same row decrements header count exactly once (60 -> 59).
      fireEvent.click(document.querySelector('[data-archived-restore="b1_1"]')!);
      await act(async () => {
        handlers?.onSessionActivity?.({ session_id: 'b1_1', scope_id: null, event: 'restored' });
      });
      await waitFor(() => expect(screen.getByText('共 59 条')).toBeTruthy());

      // 4. Keyboard focus on row 5 survives 30 -> 60 windowing transition without falling to body.
      const row5 = document.querySelector<HTMLElement>('[data-archived-row="b1_5"]')!;
      row5.focus();
      expect(document.activeElement).toBe(row5);
      fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
      await waitFor(() => expect(document.querySelector('[data-archived-loaded]')?.getAttribute('data-archived-loaded')).toBe('59'));
      expect(document.activeElement).toBe(row5);

      // 5. While a new search is in flight, count keeps settled wording (never "找到 59 条");
      //    after failing, starting another search shows skeleton (never blank white card).
      const input = screen.getByRole('textbox', { name: '搜索已归档会话' });
      fireEvent.change(input, { target: { value: 'slow' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      expect(screen.queryByText('找到 59 条')).toBeNull();
      expect(screen.getByText('共 59 条')).toBeTruthy();

      await act(async () => {
        rejectPendingSearch?.(new Error('boom'));
        await Promise.resolve();
      });
      await waitFor(() => expect(screen.getByRole('button', { name: '加载失败，点击重试' })).toBeTruthy());

      // Starting a new search from failed state shows loading skeleton, not empty white card.
      fireEvent.change(input, { target: { value: 'slow2' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      expect(document.querySelector('[aria-busy="true"]')).toBeTruthy();

      // Resolving to nothing found, then clearing search shows skeleton (never "没有已归档的会话。").
      await act(async () => {
        resolvePendingSearch?.({ total: 0, rows: [], next: null });
        await Promise.resolve();
      });
      await waitFor(() => expect(screen.getByText('没有找到匹配的已归档会话。')).toBeTruthy());
      // Make next unfiltered fetch stay pending briefly to verify skeleton replaces empty state.
      listArchivedChats.mockImplementationOnce(() => new Promise(() => {}));
      fireEvent.click(screen.getAllByRole('button', { name: '清空搜索' })[1]);
      expect(screen.queryByText('没有已归档的会话。')).toBeNull();
      expect(document.querySelector('[aria-busy="true"]')).toBeTruthy();

      // 6. IME composition end on blur commits the newly composed value in the same event.
      fireEvent.compositionStart(input);
      fireEvent.change(input, { target: { value: '中文合成' } });
      fireEvent.blur(input);
      await waitFor(() => expect(screen.getByText('中文合成命中')).toBeTruthy());

      // 7. Clicking the sidebar Archived link (`/archived`) clears active `?q=` search and reloads unfiltered.
      fireEvent.click(screen.getByRole('link', { name: '侧边栏已归档' }));
      await waitFor(() => expect((input as HTMLInputElement).value).toBe(''));
      await waitFor(() => expect(screen.getByText('b1 0')).toBeTruthy());

      // Switching container width >= 680 activates wide 4-column layout.
      pageWidth = 960;
      view.unmount();
      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <ApiContext.Provider value={api}>
            <BotsContext.Provider value={emptyBots}>
              <MemoryRouter initialEntries={['/archived']}>
                <ArchivedChatsPage />
              </MemoryRouter>
            </BotsContext.Provider>
          </ApiContext.Provider>
        </I18nextProvider>,
      );
      await waitFor(() => expect(document.querySelector('[data-archived-layout]')?.getAttribute('data-archived-layout')).toBe('wide'));
    } finally {
      window.matchMedia = origMatchMedia;
      if (origClientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origClientWidth);
      clearMobileProjectsListSnapshot();
    }
  });
});

  // ── 5. Arrival in topicList & Inbox + "archive is final" invariants ──────────

describe('restored event as arrival, drafts, and routes', () => {
  it('treats restored as reconcile in sessionActivityInboxAction (including partner topics)', () => {
    expect(sessionActivityInboxAction({ event: 'restored' })).toBe('reconcile');
    expect(sessionActivityInboxAction({ event: 'restored', visibility: 'foreground' })).toBe('reconcile');
    expect(sessionActivityInboxAction({ event: 'restored', visibility: 'topic' })).toBe('reconcile');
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
        readPartnerTopicsPage: vi.fn(),
        searchTopicList: vi.fn(),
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

  it('places an old pinned partner topic on top and grows total by 1 in a windowed Project (topic list ON)', async () => {
    vi.useFakeTimers();
    const rowOf = (id: string, over: Partial<TopicWireRow> = {}): TopicWireRow => ({
      id,
      scope_id: 'avibe::project::proj_a',
      project_id: 'proj_a',
      title: id,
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
      unread: 0,
      ...over,
    });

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
          total: 10,
          unread: 0,
        },
      ],
      open: {
        proj_a: {
          rows: [
            rowOf('sesnew00001', { sorted_at: '2026-12-24T12:00:00Z', pinned: false }),
            rowOf('sesnew00002', { sorted_at: '2026-12-24T11:00:00Z', pinned: false }),
          ],
          next: 'cur_page_2',
          unread_rest: 0,
        },
      },
      unread_projects: {},
    };

    const oldPinnedPartnerTopic = rowOf('topoldpin01', {
      title: 'Old pinned partner topic',
      visibility: 'topic',
      partner: 'product',
      pinned: true,
      sorted_at: '2026-01-01T00:00:00Z',
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: '2026-01-01T00:00:00Z',
    });

    const readTopicRow = vi.fn().mockResolvedValue(oldPinnedPartnerTopic);
    const readTopicList = vi.fn().mockResolvedValue(initial);
    let latestState: ReturnType<ReturnType<typeof createTopicListSource>['state']> | null = null;

    const source = createTopicListSource();
    source.connect({
      api: () => ({
        readTopicList,
        readTopicPage: vi.fn(),
        readPartnerTopicsPage: vi.fn(),
        searchTopicList: vi.fn(),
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
      projects: { begin: () => 0, accept: () => true },
      listRead: () => undefined,
      refused: () => undefined,
    });

    await source.readList();
    expect(latestState?.groups.proj_a?.total).toBe(10);
    expect(latestState?.groups.proj_a?.cursor).toBe('cur_page_2');

    source.onActivity({
      session_id: 'topoldpin01',
      scope_id: 'avibe::project::proj_a',
      project_id: 'proj_a',
      event: 'restored',
      visibility: 'topic',
    });

    await vi.advanceTimersByTimeAsync(500);
    expect(readTopicRow).toHaveBeenCalledWith('topoldpin01');
    expect(latestState?.groups.proj_a?.sessions?.[0]?.id).toBe('topoldpin01');
    expect(latestState?.groups.proj_a?.sessions?.[0]?.pinned).toBe(true);
    expect(latestState?.groups.proj_a?.sessions?.[0]?.partner).toBe('product');
    expect(latestState?.groups.proj_a?.total).toBe(11);
    source.dispose();
    vi.useRealTimers();
  });

  it('places an old pinned partner topic on top and grows loaded rows by 1 in a windowed Project (topic list OFF)', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const s1 = makeSession({ id: 'sesnew00001', status: 'active', pinned: false, last_active_at: '2026-12-24T12:00:00Z' });
    const s2 = makeSession({ id: 'sesnew00002', status: 'active', pinned: false, last_active_at: '2026-12-24T11:00:00Z' });
    const oldPinned = makeSession({
      id: 'topoldpin01',
      title: 'Old pinned partner topic',
      status: 'active',
      visibility: 'topic',
      partner: 'product',
      pinned: true,
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: '2026-01-01T00:00:00Z',
    });

    const listSessions = vi
      .fn()
      .mockResolvedValueOnce({
        sessions: [s1, s2],
        next_before_id: 'cur_page_2',
      })
      .mockResolvedValueOnce({
        sessions: [oldPinned, s1, s2],
        next_before_id: 'cur_page_2',
      });

    const api = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [
          {
            id: 'proj_a',
            scope_id: 'avibe::project::proj_a',
            display_name: 'Alpha',
            folder_path: '/tmp/a',
            created_at: '2026-11-01T00:00:00Z',
            last_active_at: '2026-12-24T12:00:00Z',
            archived: false,
            default_agent: null,
            capabilities: { can_chat: true, has_folder: true },
          },
        ],
        sessions: {},
      }),
      listSessions,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    let tree: WorkbenchProjectsTree | null = null;
    function Probe() {
      const value = useWorkbenchProjectsTree();
      tree = value;
      return (
        <>
          <button type="button" onClick={() => value.toggleExpanded('proj_a')}>open</button>
          <div data-testid="rows">{(value.sessionsOf('proj_a').sessions ?? []).map((s) => s.id).join(',')}</div>
        </>
      );
    }

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ToastProvider>
          <ApiContext.Provider value={api}>
            <WorkbenchProjectsProvider>
              <Probe />
            </WorkbenchProjectsProvider>
          </ApiContext.Provider>
        </ToastProvider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(tree?.projects?.length).toBe(1));
    fireEvent.click(screen.getByRole('button', { name: 'open' }));
    await waitFor(() => expect(screen.getByTestId('rows').textContent).toBe('sesnew00001,sesnew00002'));
    expect(tree?.sessionsOf('proj_a').cursor).toBe('cur_page_2');

    await act(async () => {
      handlers?.onSessionActivity?.({
        session_id: 'topoldpin01',
        scope_id: 'avibe::project::proj_a',
        project_id: 'proj_a',
        event: 'restored',
        visibility: 'topic',
      });
    });

    await waitFor(() =>
      expect(screen.getByTestId('rows').textContent).toBe('topoldpin01,sesnew00001,sesnew00002'),
    );
    expect(listSessions).toHaveBeenLastCalledWith(expect.objectContaining({ projectId: 'proj_a', cache: false }));
    expect(tree?.sessionsOf('proj_a').sessions?.[0]?.id).toBe('topoldpin01');
    expect(tree?.sessionsOf('proj_a').sessions?.[0]?.pinned).toBe(true);
    expect(tree?.sessionsOf('proj_a').sessions?.length).toBe(3);
  });

  it('Finding 3b: preserves unsent local draft across archive and browser reload, and syncs cleanly after restore without resurrecting cleared drafts', async () => {
    const cache = new SessionDraftLocalCache();
    const persistence = new SessionDraftPersistence(cache);
    const sid = 'ses_draft_roundtrip';

    // 1. User types before archive (already saved cleanly to server with serverUpdatedAt).
    persistence.cache(sid, 'unsent before archive');
    await persistence.save(sid, 'unsent before archive', async (draft) => ({
      ok: true,
      server: { text: draft.text, updatedAt: '2026-12-24T10:00:00Z' },
    }));

    // 2. Archive preserves the non-empty local draft (rebased to serverUpdatedAt = null).
    persistence.preserveForArchive(sid);
    expect(persistence.peek(sid)).toBe('unsent before archive');

    // 3. Simulate a full browser reload (new SessionDraftPersistence over the same localStorage cache).
    const afterReload = new SessionDraftPersistence(cache);
    expect(afterReload.peek(sid)).toBe('unsent before archive');

    // 4. After restore, server returns empty draft ({ text: '', updatedAt: null }):
    //    reconcileRead keeps the preserved local text with NO conflict and syncs it cleanly.
    const read1 = afterReload.beginRead(sid);
    expect(afterReload.reconcileRead(sid, read1, { text: '', updatedAt: null })).toBe('unsent before archive');
    const saved = await afterReload.retry(sid, async (draft) => {
      expect(draft.text).toBe('unsent before archive');
      expect(draft.expectedUpdatedAt).toBeNull();
      return { ok: true, server: { text: draft.text, updatedAt: '2026-12-25T00:00:00Z' } };
    });
    expect(saved.ok).toBe(true);

    // 5. Empty draft (after a completed send) stays empty across archive + restore.
    afterReload.cache(sid, '');
    afterReload.preserveForArchive(sid);
    expect(afterReload.peek(sid)).toBeNull();
  });

  it('Finding A (blocker): archived 200 blank draft from PUT /draft does not wipe local draft through retryAll or real Composer 409', async () => {
    vi.useFakeTimers();
    window.localStorage.clear();
    document.cookie = 'vibe_csrf_token=test-csrf';
    const sid = 'sesreal409a';
    let archivedOnServer = true;
    const putCalls: Array<{ text: string; expected_updated_at: string | null }> = [];

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith(`/api/sessions/${sid}/draft`) && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body ?? '{}')) as { text: string; expected_updated_at: string | null };
        putCalls.push(body);
        if (archivedOnServer) {
          // Exact server answer from vibe/ui_server.py sessions_draft_set on status == 'archived'.
          return new Response(
            JSON.stringify({ ok: true, draft: { text: '', updated_at: null } }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({ ok: true, draft: { text: body.text, updated_at: 'rev-restored' } }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    let liveApi: ApiContextType | null = null;
    let draftTimer: number | null = null;
    function RealComposerHarness({ mounted }: { mounted: boolean }) {
      const api = React.useContext(ApiContext);
      liveApi = api;
      if (!mounted || !api) return <div data-testid="archived-placeholder">archived</div>;
      return (
        <Composer
          sessionId={sid}
          initialDraft={api.getCachedSessionDraft(sid) ?? ''}
          onDraftChange={(text) => {
            api.cacheSessionDraft(sid, text);
            if (draftTimer !== null) window.clearTimeout(draftTimer);
            draftTimer = window.setTimeout(() => {
              draftTimer = null;
              void api.setSessionDraft(sid, text);
            }, 600);
          }}
          onSend={async (text) => {
            // Simulate 409 session_archived from POST /messages: keep draft, converge archived, return false.
            api.cacheSessionDraft(sid, text);
            api.convergeSessionArchived(sid);
            return false;
          }}
          voiceTarget={{ kind: 'session', label: 'chat' }}
        />
      );
    }

    const { rerender } = render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ToastProvider>
          <ApiProvider>
            <RealComposerHarness mounted />
          </ApiProvider>
        </ToastProvider>
      </I18nextProvider>,
    );

    const textarea = document.querySelector('textarea') as HTMLTextAreaElement;
    expect(textarea).not.toBeNull();
    fireEvent.change(textarea, { target: { value: 'real composer unsent words' } });
    const sendBtn = screen.getByRole('button', { name: '发送' });
    await act(async () => {
      fireEvent.click(sendBtn);
      await Promise.resolve();
    });

    // Unmount real Composer as ArchivedChatBar takes over, then advance past 600ms debounce so
    // Composer's post-unmount onDraftChange triggers PUT /draft against the archived server.
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ToastProvider>
          <ApiProvider>
            <RealComposerHarness mounted={false} />
          </ApiProvider>
        </ToastProvider>
      </I18nextProvider>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });

    // Server answered 200 with blank draft, AND an online retryAll fires while still archived:
    // the local draft MUST stay dirty and NOT be wiped!
    expect(putCalls.length).toBeGreaterThanOrEqual(1);
    await act(async () => {
      window.dispatchEvent(new Event('online'));
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(liveApi?.getCachedSessionDraft(sid)).toBe('real composer unsent words');
    expect(new SessionDraftLocalCache(window.localStorage).read(sid)).toMatchObject({
      text: 'real composer unsent words',
      dirty: true,
    });

    // Now bring the chat back: remount real Composer -> words stand in the textarea and sync cleanly.
    archivedOnServer = false;
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ToastProvider>
          <ApiProvider>
            <RealComposerHarness mounted />
          </ApiProvider>
        </ToastProvider>
      </I18nextProvider>,
    );
    const restoredTextarea = document.querySelector('textarea') as HTMLTextAreaElement;
    expect(restoredTextarea.value).toBe('real composer unsent words');

    await act(async () => {
      window.dispatchEvent(new Event('online'));
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(new SessionDraftLocalCache(window.localStorage).read(sid)).toMatchObject({
      text: 'real composer unsent words',
      dirty: false,
      serverUpdatedAt: 'rev-restored',
    });

    fetchSpy.mockRestore();
  });

  it('Finding 9: revives an open StandaloneAppRoute Show Page window when SSE restored arrives', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const getSessionResult = vi
      .fn()
      .mockResolvedValueOnce({ status: 200, session: makeSession({ id: 'sesshow0001', status: 'active' }) })
      .mockResolvedValueOnce({ status: 200, session: makeSession({ id: 'sesshow0001', status: 'active' }) });

    const api = {
      getConfig: vi.fn().mockResolvedValue({}),
      onConfigChanged: vi.fn(() => () => undefined),
      getShowPages: vi.fn().mockResolvedValue({ pages: [] }),
      getShowPageAccess: vi.fn().mockResolvedValue({ ok: true, can_use: true, can_manage: true }),
      getSessionResult,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <ToastProvider>
          <ApiContext.Provider value={api}>
            <DockProvider enabled={false}>
              <WindowManagerProvider>
                <MemoryRouter initialEntries={['/apps/show/sesshow0001']}>
                  <Routes>
                    <Route
                      path="/apps/show/:sessionId"
                      element={<StandaloneAppRoute appId="showpage" />}
                    />
                  </Routes>
                </MemoryRouter>
              </WindowManagerProvider>
            </DockProvider>
          </ApiContext.Provider>
        </ToastProvider>
      </I18nextProvider>,
    );

    await waitFor(() => expect(document.querySelector('iframe')?.getAttribute('src')).toContain('/show/sesshow0001/'));

    // Archive withdraws the Show Page frame.
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'sesshow0001', scope_id: null, event: 'archived' });
    });
    await waitFor(() => expect(document.querySelector('iframe')).toBeNull());

    // Restore brings the Show Page window back alive without a reload.
    await act(async () => {
      handlers?.onSessionActivity?.({ session_id: 'sesshow0001', scope_id: 'avibe::project::proj_a', project_id: 'proj_a', event: 'restored', visibility: 'foreground' });
    });
    await waitFor(() => expect(document.querySelector('iframe')?.getAttribute('src')).toContain('/show/sesshow0001/'));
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

    expect(zh.chat.archived.editBlockedReversible).toBe('该会话已归档，归档期间无法修改。');
    expect(en.chat.archived.editBlockedReversible).toBe("This session is archived and can't be changed while archived.");

    // Also verify SSE helper routes event='restored' to reopenLocalStoreSession.
    applyLocalStoreSessionActivity({ session_id: sid, event: 'restored' });
  });
});

describe('ArchiveSessionDialog close motion (Item 4)', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it.each([true, false])(
    'keeps DialogContent mounted with title and preview while closing (restorable=%s) and re-reads preview on reopen',
    async (restorable) => {
      const getArchivePreview = vi
        .fn()
        .mockResolvedValueOnce({ tasks: 2, watches: 0, runs: 1, queued: 0, show_page_online: true })
        .mockResolvedValueOnce({ tasks: 0, watches: 0, runs: 0, queued: 0, show_page_online: false });
      const api = { getArchivePreview } as unknown as ApiContextType;
      const i18n = makeI18n('zh');

      // Simulate CSS `[data-state="open"]` vs `[data-state="closed"]` animation
      // names (`motion-dialog`) BEFORE mount so Radix Presence's cached
      // getComputedStyle(node) sees prevAnimationName !== currentAnimationName
      // and suspends unmount until animationend, matching real browser motion.
      const realGetComputedStyle = window.getComputedStyle.bind(window);
      vi.spyOn(window, 'getComputedStyle').mockImplementation((el, pseudo) => {
        const base = realGetComputedStyle(el, pseudo);
        if (el instanceof HTMLElement && el.getAttribute('role') === 'dialog') {
          return new Proxy(base, {
            get(target, prop) {
              if (prop === 'animationName') {
                return el.getAttribute('data-state') === 'closed' ? 'dialog-out' : 'dialog-in';
              }
              const value = Reflect.get(target, prop);
              return typeof value === 'function' ? value.bind(target) : value;
            },
          });
        }
        return base;
      });

      const { rerender } = render(
        <I18nextProvider i18n={i18n}>
          <ApiContext.Provider value={api}>
            <ArchiveSessionDialog
              sessionId="sesclose0001"
              sessionTitle="要关闭的对话"
              restorable={restorable}
              open={true}
              onOpenChange={vi.fn()}
              onConfirm={vi.fn().mockResolvedValue(undefined)}
            />
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      await waitFor(() => expect(getArchivePreview).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(screen.getByText(/1 个进行中的任务/)).toBeTruthy());
      const dialog = screen.getByRole('dialog');
      expect(dialog.getAttribute('data-state')).toBe('open');
      expect(dialog.textContent).toContain('要关闭的对话');

      rerender(
        <I18nextProvider i18n={i18n}>
          <ApiContext.Provider value={api}>
            <ArchiveSessionDialog
              sessionId={null}
              sessionTitle={null}
              restorable={restorable}
              open={false}
              onOpenChange={vi.fn()}
              onConfirm={vi.fn().mockResolvedValue(undefined)}
            />
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      // Content MUST remain mounted in closed state with its title and preview
      // intact so the close motion plays instead of blinking out immediately.
      const closing = document.querySelector('[role="dialog"]');
      expect(closing).toBe(dialog);
      expect(closing?.getAttribute('data-state')).toBe('closed');
      expect(closing?.textContent).toContain('要关闭的对话');
      expect(closing?.textContent).toContain('1 个进行中的任务');
      expect(getArchivePreview).toHaveBeenCalledTimes(1);

      // Reopening the same session fetches a fresh preview instead of flashing stale counts.
      rerender(
        <I18nextProvider i18n={i18n}>
          <ApiContext.Provider value={api}>
            <ArchiveSessionDialog
              sessionId="sesclose0001"
              sessionTitle="要关闭的对话"
              restorable={restorable}
              open={true}
              onOpenChange={vi.fn()}
              onConfirm={vi.fn().mockResolvedValue(undefined)}
            />
          </ApiContext.Provider>
        </I18nextProvider>,
      );

      await waitFor(() => expect(getArchivePreview).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(screen.queryByText(/1 个进行中的任务/)).toBeNull());
    },
  );
});
