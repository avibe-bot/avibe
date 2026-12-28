// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes, useLocation } from 'react-router-dom';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  if (typeof globalThis.EventSource === 'undefined') {
    class StubEventSource extends EventTarget {
      readyState = 1;
      close() {}
    }
    (globalThis as unknown as { EventSource: typeof StubEventSource }).EventSource = StubEventSource;
  }
});

import '@/i18n';
import i18n from '@/i18n';
import { ApiProvider, useApi, type ApiContextType, type WorkbenchSession } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { ComposerBridgeContext, type ComposeTarget } from '@/context/ComposerBridgeContext';
import { DockProvider } from '@/context/DockProvider';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { ShowPageDragProvider } from '@/context/ShowPageDragProvider';
import { ToastProvider } from '@/context/ToastProvider';
import { UnsavedChangesProvider } from '@/context/UnsavedChangesProvider';
import { WindowManagerProvider } from '@/context/WindowManagerProvider';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import { WorkbenchProjectsProvider } from '@/context/WorkbenchProjectsProvider';
import { ApiError } from '@/lib/apiClient/transport';
import { forgetLocalSnapshots, setLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import { sessionDraftAttachmentsCache } from '@/lib/sessionDraftAttachmentsCache';
import * as voiceTakeStore from '@/lib/voiceTakeStore';
import {
  buildPendingUpdatePayload,
  clearAdoptedSession,
  composerKeyForSession,
  discardPendingTopic,
  isPendingTopicId,
  markPendingTopicAdopted,
  peekAdoptedSession,
  readPendingTopic,
  retryPendingTopicCreate,
  startPendingTopicCreate,
  updatePendingTopicDraft,
  updatePendingTopicMeta,
  updatePendingTopicRoute,
  updatePendingTopicStagedFiles,
} from '@/lib/pendingTopicCreate';
import { tellTopicListSwitch } from '@/lib/topicList/switchStore';
import { ChatPage } from '../ChatPage';
import { DeferredMentionEditor } from '../deferredMentionEditor';
import { RedirectNewTopic } from './RedirectNewTopic';

function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

const makeSession = (id: string, overrides: Partial<WorkbenchSession> = {}): WorkbenchSession =>
  ({
    id,
    scope_id: null,
    project_id: null,
    title: '',
    visibility: 'topic',
    partner: 'main',
    status: 'active',
    pinned: false,
    agent_status: 'idle',
    metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_initial' },
    created_at: '2026-12-27T00:00:00Z',
    updated_at: '2026-12-27T00:00:00Z',
    last_active_at: '2026-12-27T00:00:00Z',
    ...overrides,
  }) as WorkbenchSession;

const FULL_CAPABILITIES = {
  can_read_instance: true,
  can_chat: true,
  can_manage_instance: true,
  can_use_show_pages: true,
  can_use_vault_secrets: false,
  can_use_system: true,
  can_manage_access: true,
  can_change_owner_machine_settings: true,
  can_manage_instance_binding: true,
};

const EMPTY_BOTS: BotsState = {
  bots: [],
  loaded: true,
  canManage: true,
  mainBotUnavailable: false,
  displayName: (bot) => bot.display_name || bot.handle,
  botForHandle: () => undefined,
  botForSession: () => undefined,
  refresh: async () => undefined,
};

describe('pendingTopicCreate + RedirectNewTopic', () => {
  beforeEach(async () => {
    await forgetLocalSnapshots();
    setLocalSnapshotPrincipal('local');
  });

  afterEach(() => {
    cleanup();
  });

  it('keeps a stable Composer key across pending -> real session adoption and hands off session non-destructively', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({
      api,
      partner: 'main',
      projectId: 'proj_1',
      initialDraft: '"quoted" ',
    });
    expect(isPendingTopicId(entry.id)).toBe(true);
    expect(composerKeyForSession(entry.id)).toBe(entry.id);
    expect(entry.draftText).toBe('"quoted" ');
    expect(createSession).toHaveBeenCalledWith(
      { partner: 'main', project_id: 'proj_1', reuse_empty: true },
      { quiet: true },
    );

    const created = makeSession('top_adopted_1', { project_id: 'proj_1' });
    resolveCreate(created);
    await entry.promise;

    expect(composerKeyForSession('top_adopted_1')).toBe(entry.id);
    expect(peekAdoptedSession('top_adopted_1')?.id).toBe('top_adopted_1');
    clearAdoptedSession('top_adopted_1');
    expect(peekAdoptedSession('top_adopted_1')).toBeNull();
    markPendingTopicAdopted(entry.id);
    discardPendingTopic(entry.id, api);
    expect(discardEmptySession).not.toHaveBeenCalled();
  });

  it('silently discards an untouched pending empty topic with its token if left before creation resolves', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null });
    discardPendingTopic(entry.id, api);
    resolveCreate(makeSession('ses_abandoned', { metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_ab' } }));
    await entry.promise;

    expect(discardEmptySession).toHaveBeenCalledWith('ses_abandoned', { keepalive: true, token: 'tok_ab' });
    expect(readPendingTopic(entry.id)).toBeNull();
  });

  it('preserves typed words and title edits if the user leaves before POST resolves instead of discarding', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const cacheSessionDraft = vi.fn();
    const setSessionDraft = vi.fn(async () => ({ ok: true, draft: { text: '', updated_at: null } }));
    const updateSession = vi.fn(async () => makeSession('ses_kept'));
    const api = { createSession, discardEmptySession, cacheSessionDraft, setSessionDraft, updateSession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null });
    updatePendingTopicDraft(entry.id, 'words written before POST landed');
    updatePendingTopicMeta(entry.id, { title: 'Early title' });
    expect(buildPendingUpdatePayload(entry)).toEqual({ title: 'Early title' });

    discardPendingTopic(entry.id, api);
    resolveCreate(makeSession('ses_kept'));
    await entry.promise;

    expect(discardEmptySession).not.toHaveBeenCalled();
    expect(cacheSessionDraft).toHaveBeenCalledWith('ses_kept', 'words written before POST landed');
    expect(setSessionDraft).toHaveBeenCalledWith('ses_kept', 'words written before POST landed');
    expect(updateSession).toHaveBeenCalledWith('ses_kept', { title: 'Early title' });
  });

  it('does not discard a pending topic while files are staged', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null });
    updatePendingTopicStagedFiles(entry.id, [new File(['payload'], 'staged.txt', { type: 'text/plain' })]);
    discardPendingTopic(entry.id, api);
    resolveCreate(makeSession('ses_with_file'));
    await entry.promise;

    expect(discardEmptySession).not.toHaveBeenCalled();
  });

  it('preserves a pending topic left mid-POST with preserve=true (e.g. voice-only take)', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null });
    discardPendingTopic(entry.id, api, entry, { preserve: true });
    resolveCreate(makeSession('ses_with_voice'));
    await entry.promise;

    expect(discardEmptySession).not.toHaveBeenCalled();
  });

  it('maps bot_unavailable / unknown_bot to localized partnerGone copy and retries cleanly on send', async () => {
    const createSession = vi
      .fn<ApiContextType['createSession']>()
      .mockRejectedValueOnce(new ApiError('bot_unavailable', 409, 'bot_unavailable'))
      .mockResolvedValueOnce(makeSession('ses_retried', { visibility: 'foreground', partner: undefined }));
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({
      api,
      partner: 'gone_bot',
      projectId: null,
      fallbackError: 'Create failed',
      partnerGoneError: 'This Bot is no longer here. Go back and choose again.',
    });
    await entry.promise;
    expect(readPendingTopic(entry.id)?.status).toBe('failed');
    expect(readPendingTopic(entry.id)?.error).toBe('This Bot is no longer here. Go back and choose again.');

    const retried = await retryPendingTopicCreate(entry.id, api, 'Create failed');
    expect(retried?.id).toBe('ses_retried');
    expect(composerKeyForSession('ses_retried')).toBe(entry.id);
  });

  it('migrates legacy NewTopicPage sessionStorage drafts and retains recovery until adoption completes', async () => {
    setLocalSnapshotPrincipal('local');
    const legacyKey = 'avibe:new-topic-draft:v1:local::with:main@proj_legacy';
    window.sessionStorage.setItem(legacyKey, 'unsent words before upgrade');
    const createSession = vi.fn(async () => makeSession('top_migrated', { project_id: 'proj_legacy' }));
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: 'main', projectId: 'proj_legacy' });
    expect(entry.initialDraft).toBe('unsent words before upgrade');
    expect(entry.draftText).toBe('unsent words before upgrade');
    // Still durable while creation is pending (survives reload before adoption).
    expect(window.sessionStorage.getItem(legacyKey)).toBe('unsent words before upgrade');
    await entry.promise;
    markPendingTopicAdopted(entry.id);
    expect(window.sessionStorage.getItem(legacyKey)).toBeNull();
  });

  it('persists unsent words on a failed creation leave and restores them on the next attempt', async () => {
    setLocalSnapshotPrincipal('local');
    const createSession = vi
      .fn<ApiContextType['createSession']>()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(makeSession('top_recovered', { project_id: 'proj_rec' }));
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const first = startPendingTopicCreate({ api, partner: 'main', projectId: 'proj_rec' });
    await first.promise;
    updatePendingTopicDraft(first.id, 'must survive failed leave');
    discardPendingTopic(first.id, api);

    const second = startPendingTopicCreate({ api, partner: 'main', projectId: 'proj_rec' });
    expect(second.initialDraft).toBe('must survive failed leave');
    expect(second.draftText).toBe('must survive failed leave');
    await second.promise;
  });

  it('clears pending recovery drafts on sign-out and ignores late callbacks from before sign-out', async () => {
    setLocalSnapshotPrincipal('remote:alice');
    let rejectCreate!: (err: Error) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((_resolve, reject) => { rejectCreate = reject; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: 'main', projectId: 'proj_signout' });
    updatePendingTopicDraft(entry.id, 'private draft before signout');
    const storageKey = 'avibe:new-topic-draft:v1:remote:alice::with:main@proj_signout';
    expect(window.sessionStorage.getItem(storageKey)).toBe('private draft before signout');

    // Real sign-out boundary clears storage + active entries and fences late rejections.
    await forgetLocalSnapshots();
    expect(window.sessionStorage.getItem(storageKey)).toBeNull();
    expect(readPendingTopic(entry.id)).toBeNull();

    rejectCreate(new Error('late network error'));
    await entry.promise;
    expect(window.sessionStorage.getItem(storageKey)).toBeNull();
  });

  it('redirects legacy /topics/new links into immediate /chat/<pending> creation, or / when disabled', async () => {
    const createSession = vi.fn(async () => makeSession('top_from_link'));
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession } as unknown as ApiContextType;

    const wrap = (topicList: boolean, node: React.ReactNode) => (
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'local',
          instanceRole: 'owner',
          capabilities: FULL_CAPABILITIES,
          readerPrincipal: 'local',
          topicList,
          reviseLatest: false,
          letters: false,
        }}
      >
        <ApiContext.Provider value={api}>{node}</ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>
    );

    const { getByTestId, unmount } = render(
      wrap(
        true,
        <MemoryRouter initialEntries={['/topics/new?with=product&project=proj_2']}>
          <Where />
          <Routes>
            <Route path="/topics/new" element={<RedirectNewTopic />} />
            <Route path="/chat/:sessionId" element={null} />
            <Route path="/" element={null} />
          </Routes>
        </MemoryRouter>,
      ),
    );

    await waitFor(() => expect(getByTestId('where').textContent).toMatch(/^\/chat\/__new_/));
    expect(createSession).toHaveBeenCalledWith(
      { partner: 'product', project_id: 'proj_2', reuse_empty: true },
      { quiet: true },
    );
    unmount();

    const second = render(
      wrap(
        false,
        <MemoryRouter initialEntries={['/topics/new']}>
          <Where />
          <Routes>
            <Route path="/topics/new" element={<RedirectNewTopic />} />
            <Route path="/" element={null} />
          </Routes>
        </MemoryRouter>,
      ),
    );
    await waitFor(() => expect(second.getByTestId('where').textContent).toBe('/'));
  });
});

describe('Real ChatPage + Real Composer adoption, staged files, send failure restore, and token-safe leave', () => {
  const realFetch = globalThis.fetch;

  beforeEach(async () => {
    vi.useRealTimers();
    for (const name of ['ResizeObserver', 'IntersectionObserver']) {
      vi.stubGlobal(name, class {
        observe() {}
        unobserve() {}
        disconnect() {}
      });
    }
    if (!('isContentEditable' in HTMLElement.prototype)) {
      Object.defineProperty(HTMLElement.prototype, 'isContentEditable', {
        configurable: true,
        get(this: HTMLElement) {
          return this.closest('[contenteditable="true"]') !== null;
        },
      });
    }
    Range.prototype.getBoundingClientRect = () => new DOMRect();
    Range.prototype.getClientRects = () =>
      ({ length: 0, item: () => null, [Symbol.iterator]: [][Symbol.iterator] }) as unknown as DOMRectList;
    await DeferredMentionEditor.preload();
    tellTopicListSwitch(true);
    await forgetLocalSnapshots();
    setLocalSnapshotPrincipal('local');
    document.cookie = 'vibe_csrf_token=test-csrf';
    await i18n.changeLanguage('en');
  });

  afterEach(async () => {
    cleanup();
    globalThis.fetch = realFetch;
    tellTopicListSwitch(false);
    await forgetLocalSnapshots();
    vi.restoreAllMocks();
  });

  function mountRealChat(initialPath = '/topics/new') {
    const wrap = (node: React.ReactNode) => (
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'local',
          instanceRole: 'owner',
          capabilities: FULL_CAPABILITIES,
          readerPrincipal: 'local',
          topicList: true,
          reviseLatest: false,
          letters: false,
        }}
      >
        <UnsavedChangesProvider>{node}</UnsavedChangesProvider>
      </InstanceAuthorizationContext.Provider>
    );
    const router = createMemoryRouter(
      [
        { path: '/', element: <div>Home</div> },
        { path: '/inbox', element: <div>Inbox</div> },
        { path: '/projects', element: <div>Projects</div> },
        { path: '/topics/new', element: wrap(<RedirectNewTopic />) },
        { path: '/chat/:sessionId', element: wrap(<ChatPage />) },
      ],
      { initialEntries: ['/projects', initialPath], initialIndex: 1 },
    );
    const emptyInbox = {
      unreadBySession: {},
      totalUnread: 0,
      inboxSessions: [],
      markSessionReadLocal: vi.fn(),
      seedSessionUnread: vi.fn(),
    } as unknown as InboxState;
    let latestCompose: ComposeTarget | null = null;
    let latestApi: ApiContextType | null = null;
    function CaptureApi() {
      const api = useApi();
      React.useEffect(() => {
        latestApi = api;
      }, [api]);
      return null;
    }
    const bridge = {
      target: null,
      setTarget: vi.fn(),
      compose: null,
      setCompose: (next: ComposeTarget | null) => {
        latestCompose = next;
      },
    };
    const rendered = render(
      <ToastProvider>
        <ApiProvider>
          <CaptureApi />
          <ShowPageDragProvider>
            <DockProvider>
              <WindowManagerProvider>
                <WorkbenchProjectsProvider>
                  <WorkbenchInboxContext.Provider value={emptyInbox}>
                    <BotsContext.Provider value={EMPTY_BOTS}>
                      <ComposerBridgeContext.Provider value={bridge}>
                        <RouterProvider router={router} />
                      </ComposerBridgeContext.Provider>
                    </BotsContext.Provider>
                  </WorkbenchInboxContext.Provider>
                </WorkbenchProjectsProvider>
              </WindowManagerProvider>
            </DockProvider>
          </ShowPageDragProvider>
        </ApiProvider>
      </ToastProvider>,
    );
    return { router, rendered, getCompose: () => latestCompose, getApi: () => latestApi };
  }

  it('keeps the exact same Composer textbox DOM node and staged file across pending -> real adoption and uploads on Send', async () => {
    let resolveCreate!: (res: Response) => void;
    const uploadedTo: string[] = [];
    const sentMessages: Array<{ url: string; body: Record<string, unknown> }> = [];
    const createdRow = makeSession('ses_adopted_dom', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_dom_1' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url.includes('/api/sessions/ses_adopted_dom/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_adopted_dom/attachments') && method === 'POST') {
        uploadedTo.push(url);
        return new Response(
          JSON.stringify({
            token: 'att_tok_1',
            url: '/api/media/att_tok_1',
            kind: 'file',
            mime: 'text/plain',
            size: 7,
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_adopted_dom/messages') && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        sentMessages.push({ url, body });
        return new Response(
          JSON.stringify({ ok: true, id: 'msg_1', session_id: 'ses_adopted_dom', text: body.text }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    const { router, getCompose } = mountRealChat();
    const pendingBox = await screen.findByRole('textbox');
    await waitFor(() => expect(getCompose()).not.toBeNull());
    expect(router.state.location.pathname).toMatch(/^\/chat\/__new_/);

    // Type words and stage a file BEFORE POST /api/sessions resolves.
    act(() => {
      expect(getCompose()!.appendLine('keep this node alive')).toBe(true);
    });
    await waitFor(() => expect(pendingBox.textContent ?? '').toContain('keep this node alive'));

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(['payload'], 'spec.txt', { type: 'text/plain' })] },
    });
    await screen.findByText('spec.txt');

    // Now resolve POST /api/sessions -> ChatPage adopts /chat/ses_adopted_dom.
    await act(async () => {
      resolveCreate(
        new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
    });
    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/ses_adopted_dom'));

    // Exact same DOM node (Composer NEVER unmounted!), words and staged file both intact,
    // and adoption immediately promotes the staged file into the real session's upload+cache lifecycle!
    const adoptedBox = screen.getByRole('textbox');
    expect(adoptedBox).toBe(pendingBox);
    expect(adoptedBox.textContent ?? '').toContain('keep this node alive');
    expect(screen.getByText('spec.txt')).toBeTruthy();
    await waitFor(() => expect(uploadedTo.length).toBe(1));

    // Clicking Send submits the message using the already-uploaded attachment token without double-uploading.
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sentMessages.length).toBe(1));
    expect(uploadedTo.length).toBe(1);
    expect(sentMessages[0].body.text).toBe('keep this node alive');
  });

  it('restores words and attachments when a message submitted while pending fails on POST /messages', async () => {
    let resolveCreate!: (res: Response) => void;
    const createdRow = makeSession('ses_send_fail', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_sf_1' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url.includes('/api/sessions/ses_send_fail/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_send_fail/attachments') && method === 'POST') {
        return new Response(
          JSON.stringify({
            token: 'att_fail_1',
            url: '/api/media/att_fail_1',
            kind: 'file',
            mime: 'text/plain',
            size: 4,
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_send_fail/messages') && method === 'POST') {
        return new Response(JSON.stringify({ error: 'backend_down' }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    const { router, getCompose } = mountRealChat();
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(getCompose()).not.toBeNull());

    act(() => {
      expect(getCompose()!.appendLine('must survive failed send')).toBe(true);
    });
    await waitFor(() => expect(box.textContent ?? '').toContain('must survive failed send'));
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(['data'], 'keep.txt', { type: 'text/plain' })] },
    });
    await screen.findByText('keep.txt');

    // Submit while POST /api/sessions is still in flight, then resolve create.
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await act(async () => {
      resolveCreate(
        new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
    });

    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/ses_send_fail'));
    // Because POST /messages returned 500, Composer restores BOTH words and the attachment chip!
    await waitFor(() => expect(screen.getByRole('textbox').textContent ?? '').toContain('must survive failed send'));
    expect(screen.getByText('keep.txt')).toBeTruthy();
  });

  it('passes opened_empty_token when leaving an untouched empty topic so a concurrent reuse cannot be deleted', async () => {
    const discardUrls: string[] = [];
    const createdRow = makeSession('ses_tok_leave', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_keep_safe' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Response(JSON.stringify(createdRow), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/sessions/ses_tok_leave/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_tok_leave/empty') && method === 'DELETE') {
        discardUrls.push(url);
        return new Response(JSON.stringify({ ok: true, deleted: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    const { router } = mountRealChat();
    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/ses_tok_leave'));
    await screen.findByRole('textbox');

    // Leave untouched to /projects -> DELETE /empty carries ?token=tok_keep_safe.
    await act(async () => {
      await router.navigate('/projects');
    });
    await waitFor(() => expect(discardUrls.length).toBe(1));
    expect(discardUrls[0]).toContain('token=tok_keep_safe');
  });

  it('sends exclude_session_ids for locally cached drafts when creating with reuse_empty', async () => {
    const createBodies: Array<Record<string, unknown>> = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        createBodies.push(JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>);
        return new Response(JSON.stringify(makeSession('ses_fresh_2', { visibility: 'foreground', partner: undefined })), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    let capturedApi: ApiContextType | null = null;
    function CaptureApi({ onReady }: { onReady: (api: ApiContextType) => void }) {
      const api = useApi();
      React.useEffect(() => {
        onReady(api);
      }, [api, onReady]);
      return null;
    }

    render(
      <ToastProvider>
        <ApiProvider>
          <CaptureApi onReady={(api) => { capturedApi = api; }} />
        </ApiProvider>
      </ToastProvider>,
    );
    await waitFor(() => expect(capturedApi).not.toBeNull());
    capturedApi!.cacheSessionDraft('ses_remote_draft_1', 'unsent non-owner draft');
    await capturedApi!.createSession({ project_id: 'proj_1', reuse_empty: true });

    expect(createBodies.length).toBe(1);
    expect(createBodies[0].exclude_session_ids).toContain('ses_remote_draft_1');
  });

  it('preserves legacy uncertain-send state, blocks duplicate send, links to original session, and creates after dismiss', async () => {
    setLocalSnapshotPrincipal('local');
    window.sessionStorage.setItem('avibe:new-topic-draft:v1:local', 'maybe already sent words');
    window.sessionStorage.setItem(
      'avibe:new-topic-uncertain:v1:local',
      JSON.stringify({ sessionId: 'ses_maybe_sent_99', error: 'Connection lost during send' }),
    );
    const createdRow = makeSession('ses_after_dismiss', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_after_1' },
    });
    let createCalls = 0;
    let sendCalls = 0;
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        createCalls += 1;
        return new Response(JSON.stringify(createdRow), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/messages') && method === 'POST') {
        sendCalls += 1;
        return new Response(JSON.stringify({ ok: true }), {
          status: 202,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/sessions/ses_after_dismiss/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    const { router } = mountRealChat();
    await screen.findByText(/Connection lost during send/);
    const inspectLink = screen.getByRole('link');
    expect(inspectLink.getAttribute('href')).toBe('/chat/ses_maybe_sent_99');
    expect(createCalls).toBe(0);

    // Draft is preserved and sending is blocked until user dismisses the uncertain state.
    const box = await screen.findByRole('textbox');
    expect(box.textContent ?? '').toContain('maybe already sent words');
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await act(async () => {});
    expect(createCalls).toBe(0);
    expect(sendCalls).toBe(0);

    // Dismissing clears the legacy uncertain key and starts the new session.
    const dismissBtn = document.querySelector('[data-dismiss-uncertain]') as HTMLButtonElement;
    expect(dismissBtn).not.toBeNull();
    fireEvent.click(dismissBtn);
    await waitFor(() => expect(createCalls).toBe(1));
    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/ses_after_dismiss'));
    expect(window.sessionStorage.getItem('avibe:new-topic-uncertain:v1:local')).toBeNull();
  });

  it('awaits pending route PATCH before sending first message and retains words if the route PATCH fails', async () => {
    let resolveCreate!: (res: Response) => void;
    let resolvePatch!: (res: Response) => void;
    const events: string[] = [];
    const createdRow = makeSession('ses_route_first', {
      visibility: 'foreground',
      partner: undefined,
      agent_name: 'vibey',
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_rf_1' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url.includes('/api/sessions/ses_route_first') && method === 'PATCH') {
        events.push('patch:start');
        return new Promise<Response>((resolve) => {
          resolvePatch = (res) => {
            events.push(`patch:end:${res.status}`);
            resolve(res);
          };
        });
      }
      if (url.includes('/api/sessions/ses_route_first/messages') && method === 'POST') {
        events.push('send:post');
        return new Response(JSON.stringify({ ok: true, id: 'msg_rf' }), {
          status: 202,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/sessions/ses_route_first/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    const { router, getCompose } = mountRealChat();
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(getCompose()).not.toBeNull());
    const pendingId = router.state.location.pathname.replace(/^\/chat\//, '');

    // Simulate user changing Agent/model while creation is still pending, then clicking Send.
    updatePendingTopicRoute(pendingId, { agent_name: 'claude', agent_backend: 'claude', model: 'claude-opus-5-6' });
    act(() => {
      expect(getCompose()!.appendLine('run on claude only')).toBe(true);
    });
    await waitFor(() => expect(box.textContent ?? '').toContain('run on claude only'));

    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await act(async () => {
      resolveCreate(
        new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
    });

    // PATCH starts BEFORE any POST /messages is sent.
    await waitFor(() => expect(events).toEqual(['patch:start']));

    // Reject the route PATCH -> POST /messages MUST NOT fire and words remain in Composer.
    await act(async () => {
      resolvePatch(
        new Response(JSON.stringify({ error: 'backend_unavailable' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    });
    await act(async () => {});
    expect(events).toEqual(['patch:start', 'patch:end:409']);
    expect(screen.getByRole('textbox').textContent ?? '').toContain('run on claude only');
  });

  it('finishes a begun send without pulling the user back when navigating to /inbox before creation resolves', async () => {
    let resolveCreate!: (res: Response) => void;
    const sentMessages: Array<{ url: string; body: Record<string, unknown> }> = [];
    const createdRow = makeSession('ses_sent_after_leave', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_leave_send_1' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url.includes('/api/sessions/ses_sent_after_leave/attachments') && method === 'POST') {
        return new Response(
          JSON.stringify({
            token: 'att_leave_1',
            url: '/api/media/att_leave_1',
            kind: 'file',
            mime: 'text/plain',
            size: 5,
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_sent_after_leave/messages') && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        sentMessages.push({ url, body });
        return new Response(
          JSON.stringify({ ok: true, id: 'msg_leave_1', session_id: 'ses_sent_after_leave', text: body.text }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }) as typeof fetch;

    const { router, getCompose } = mountRealChat();
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(getCompose()).not.toBeNull());

    act(() => {
      expect(getCompose()!.appendLine('deliver even after I leave')).toBe(true);
    });
    await waitFor(() => expect(box.textContent ?? '').toContain('deliver even after I leave'));
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(['hello'], 'brief.txt', { type: 'text/plain' })] },
    });
    await screen.findByText('brief.txt');

    // Click Send, then immediately navigate away to /inbox BEFORE POST /api/sessions resolves!
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await act(async () => {
      await router.navigate('/inbox');
    });
    expect(router.state.location.pathname).toBe('/inbox');

    // Resolve POST /api/sessions while on /inbox: user MUST stay on /inbox and the message MUST still post!
    await act(async () => {
      resolveCreate(
        new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
    });
    await waitFor(() => expect(sentMessages.length).toBe(1));
    expect(router.state.location.pathname).toBe('/inbox');
    // Off-page send must clear the adopted snapshot so reopening fetches live history instead of an empty adopted row.
    expect(peekAdoptedSession('ses_sent_after_leave')).toBeNull();
    expect(sentMessages[0].body.text).toBe('deliver even after I leave');
    const content = sentMessages[0].body.content as { attachments?: Array<{ token: string }> } | undefined;
    expect(content?.attachments?.[0]?.token).toBe('att_leave_1');
  });

  it('never writes back into the pending recovery slot once an entry has been adopted', async () => {
    setLocalSnapshotPrincipal('local');
    const recoveryKey = 'avibe:new-topic-draft:v1:local';
    const created = makeSession('ses_already_adopted', { visibility: 'foreground', partner: undefined });
    const createSession = vi.fn(async () => created);
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null });
    updatePendingTopicDraft(entry.id, 'before adoption');
    expect(window.sessionStorage.getItem(recoveryKey)).toBe('before adoption');
    await entry.promise;
    markPendingTopicAdopted(entry.id, created);
    expect(window.sessionStorage.getItem(recoveryKey)).toBeNull();

    // Late write to the already-adopted pending id must NOT refill sessionStorage recovery.
    updatePendingTopicDraft(entry.id, 'late write after adoption');
    expect(window.sessionStorage.getItem(recoveryKey)).toBeNull();
  });

  it('halts deferred send, uploads, and draft recovery if the reader signs out or switches mid-flight', async () => {
    setLocalSnapshotPrincipal('local');
    let resolveCreate!: (res: Response) => void;
    let resolveUpload!: (res: Response) => void;
    const sentMessages: string[] = [];
    const savedDrafts: string[] = [];
    const createdRow = makeSession('ses_fence_signout', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_fence_1' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url.includes('/api/sessions/ses_fence_signout/attachments') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveUpload = resolve;
        });
      }
      if (url.includes('/api/sessions/ses_fence_signout/messages') && method === 'POST') {
        sentMessages.push(url);
        return new Response(JSON.stringify({ ok: true, id: 'msg_should_not_send' }), {
          status: 202,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/sessions/ses_fence_signout/draft') && method === 'PUT') {
        savedDrafts.push(url);
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { router, getCompose } = mountRealChat();
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(getCompose()).not.toBeNull());

    act(() => {
      expect(getCompose()!.appendLine('reader A confidential words')).toBe(true);
    });
    await waitFor(() => expect(box.textContent ?? '').toContain('reader A confidential words'));
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(['secret bytes'], 'private.txt', { type: 'text/plain' })] },
    });
    await screen.findByText('private.txt');

    // Click Send, then navigate to /inbox so continuation runs off-page.
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await act(async () => {
      await router.navigate('/inbox');
    });
    await act(async () => {
      resolveCreate(
        new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
    });
    await waitFor(() => expect(resolveUpload).toBeTypeOf('function'));

    // Sign out and switch to another reader while attachment upload is still in flight.
    await act(async () => {
      await forgetLocalSnapshots();
      setLocalSnapshotPrincipal('remote:reader_b');
    });
    await act(async () => {
      resolveUpload(
        new Response(
          JSON.stringify({
            token: 'att_fence_1',
            url: '/api/media/att_fence_1',
            kind: 'file',
            mime: 'text/plain',
            size: 12,
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await Promise.resolve();
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40));
    });

    expect(sentMessages).toEqual([]);
    expect(savedDrafts).toEqual([]);
    expect(window.sessionStorage.getItem('avibe:new-topic-draft:v1:remote:reader_b')).toBeNull();
  });

  it('never leaks an open chat saved draft into a + new topic, including pressing + twice in a row', async () => {
    const existingB = makeSession('top_existing_b', {
      visibility: 'topic',
      partner: 'alpha',
      metadata: { partner: 'alpha' },
    });
    const createdByPartner: Record<string, WorkbenchSession> = {
      beta: makeSession('top_partner_beta', {
        visibility: 'topic',
        partner: 'beta',
        metadata: { partner: 'beta', opened_empty_by: 'local', opened_empty_token: 'tok_beta' },
      }),
      gamma: makeSession('top_partner_gamma', {
        visibility: 'topic',
        partner: 'gamma',
        metadata: { partner: 'gamma', opened_empty_by: 'local', opened_empty_token: 'tok_gamma' },
      }),
      delta: makeSession('top_partner_delta', {
        visibility: 'topic',
        partner: 'delta',
        metadata: { partner: 'delta', opened_empty_by: 'local', opened_empty_token: 'tok_delta' },
      }),
    };
    const draftPuts: Array<{ url: string; text: string }> = [];
    const sentMessages: Array<{ url: string; text: string }> = [];

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { partner?: string };
        const row = createdByPartner[body.partner ?? 'beta']!;
        return new Response(JSON.stringify(row), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/sessions/top_existing_b/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: existingB,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: 'private words for partner B', updated_at: '2026-12-28T05:00:00Z' },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      for (const row of Object.values(createdByPartner)) {
        if (url.includes(`/api/sessions/${row.id}/bootstrap`)) {
          return new Response(
            JSON.stringify({
              session: row,
              capabilities: { can_chat: true },
              agents: [],
              default_agent_name: null,
              config: { ui: {} },
              messages: [],
              next_after_id: null,
              next_before_id: null,
              turn_state: { foreground: 'idle', background_activities: [] },
              queued: [],
              draft: { text: '', updated_at: null },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
      }
      if (url.includes('/draft') && method === 'PUT') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { text?: string };
        draftPuts.push({ url, text: body.text ?? '' });
        return new Response(JSON.stringify({ ok: true, draft: { text: body.text ?? '', updated_at: '2026-12-28T05:01:00Z' } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/messages') && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { text?: string };
        sentMessages.push({ url, text: body.text ?? '' });
        return new Response(JSON.stringify({ ok: true, id: 'msg_c_1', text: body.text ?? '' }), {
          status: 202,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ ok: true, deleted: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { router, getCompose, getApi } = mountRealChat('/chat/top_existing_b');
    await waitFor(() => expect(getApi()).not.toBeNull());
    await waitFor(() => expect(screen.getByRole('textbox').textContent ?? '').toContain('private words for partner B'));
    expect(getApi()!.getCachedSessionDraft('top_existing_b')).toBe('private words for partner B');

    // Press + for another partner inside the same mounted ChatPage instance.
    await act(async () => {
      const entry = startPendingTopicCreate({ api: getApi()!, partner: 'beta', projectId: null });
      await router.navigate(`/chat/${entry.id}`);
    });
    expect((screen.getByRole('textbox').textContent ?? '').trim()).toBe('');

    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/top_partner_beta'));
    expect((screen.getByRole('textbox').textContent ?? '').trim()).toBe('');
    expect(getApi()!.getCachedSessionDraft('top_existing_b')).toBe('private words for partner B');
    expect(getApi()!.getCachedSessionDraft('top_partner_beta')).toBeNull();
    expect(draftPuts.filter((d) => d.url.includes('top_partner_beta'))).toEqual([]);

    // Sending from the new topic carries only its own freshly typed message, never B's draft.
    act(() => {
      expect(getCompose()!.appendLine('fresh words for beta')).toBe(true);
    });
    await waitFor(() => expect(screen.getByRole('textbox').textContent ?? '').toContain('fresh words for beta'));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sentMessages.length).toBe(1));
    expect(sentMessages[0]).toEqual({
      url: expect.stringContaining('/api/sessions/top_partner_beta/messages'),
      text: 'fresh words for beta',
    });

    // Return to open chat B (saved draft intact) and press + TWICE in a row.
    await act(async () => {
      await router.navigate('/chat/top_existing_b');
    });
    await waitFor(() => expect(screen.getByRole('textbox').textContent ?? '').toContain('private words for partner B'));

    await act(async () => {
      const first = startPendingTopicCreate({ api: getApi()!, partner: 'gamma', projectId: null });
      await router.navigate(`/chat/${first.id}`);
    });
    expect((screen.getByRole('textbox').textContent ?? '').trim()).toBe('');

    await act(async () => {
      const second = startPendingTopicCreate({ api: getApi()!, partner: 'delta', projectId: null });
      await router.navigate(`/chat/${second.id}`);
    });
    expect((screen.getByRole('textbox').textContent ?? '').trim()).toBe('');

    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/top_partner_delta'));
    expect((screen.getByRole('textbox').textContent ?? '').trim()).toBe('');
    expect(getApi()!.getCachedSessionDraft('top_existing_b')).toBe('private words for partner B');
    expect(getApi()!.getCachedSessionDraft('top_partner_gamma')).toBeNull();
    expect(getApi()!.getCachedSessionDraft('top_partner_delta')).toBeNull();
    expect(draftPuts.filter((d) => d.url.includes('top_partner_gamma') || d.url.includes('top_partner_delta'))).toEqual([]);
  });

  it.each(['network', 503] as const)(
    'persists words and uploaded files into session draft caches when an off-page send fails with %s',
    async (failureKind) => {
      let resolveCreate!: (res: Response) => void;
      const createdId = `ses_offpage_fail_${failureKind}`;
      const createdRow = makeSession(createdId, {
        visibility: 'foreground',
        partner: undefined,
        metadata: { opened_empty_by: 'local', opened_empty_token: `tok_fail_${failureKind}` },
      });

      globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.endsWith('/api/sessions') && method === 'POST') {
          return new Promise<Response>((resolve) => {
            resolveCreate = resolve;
          });
        }
        if (url.includes(`/api/sessions/${createdId}/attachments`) && method === 'POST') {
          return new Response(
            JSON.stringify({
              token: `att_fail_${failureKind}`,
              url: `/api/media/att_fail_${failureKind}`,
              kind: 'file',
              mime: 'text/plain',
              size: 5,
            }),
            { status: 201, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url.includes(`/api/sessions/${createdId}/messages`) && method === 'POST') {
          if (failureKind === 'network') {
            throw new TypeError('NetworkError when attempting to fetch resource');
          }
          return new Response(JSON.stringify({ error: 'service unavailable' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.includes('/turn-state')) {
          return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }) as typeof fetch;

      const { router, getCompose, getApi } = mountRealChat();
      const box = await screen.findByRole('textbox');
      await waitFor(() => expect(getCompose()).not.toBeNull());
      await waitFor(() => expect(getApi()).not.toBeNull());

      act(() => {
        expect(getCompose()!.appendLine('keep me on off-page fail')).toBe(true);
      });
      await waitFor(() => expect(box.textContent ?? '').toContain('keep me on off-page fail'));
      const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
      fireEvent.change(fileInput, {
        target: { files: [new File(['hello'], 'brief.txt', { type: 'text/plain' })] },
      });
      await screen.findByText('brief.txt');

      fireEvent.click(screen.getByRole('button', { name: 'Send' }));
      await act(async () => {
        await router.navigate('/inbox');
      });
      await act(async () => {
        resolveCreate(
          new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
        );
      });

      await waitFor(() => expect(getApi()!.getCachedSessionDraft(createdId)).toBe('keep me on off-page fail'));
      expect(sessionDraftAttachmentsCache.read(createdId)).toEqual([
        expect.objectContaining({
          token: `att_fail_${failureKind}`,
          name: 'brief.txt',
        }),
      ]);
      expect(peekAdoptedSession(createdId)).toBeNull();
    },
  );

  it('finishes a queued immediate send when Back interrupts the adoption transition before the real route commits', async () => {
    let resolveCreate!: (res: Response) => void;
    const createdId = 'ses_fastback_send';
    const sentMessages: Array<{ url: string; body: Record<string, unknown> }> = [];
    const bootstrapCalls: string[] = [];
    const createdRow = makeSession(createdId, {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_fb_send' },
    });

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      }
      if (url.includes(`/api/sessions/${createdId}/bootstrap`)) {
        bootstrapCalls.push(url);
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes(`/api/sessions/${createdId}/attachments`) && method === 'POST') {
        return new Response(
          JSON.stringify({
            token: 'att_fb_1',
            url: '/api/media/att_fb_1',
            kind: 'file',
            mime: 'text/plain',
            size: 6,
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes(`/api/sessions/${createdId}/messages`) && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        sentMessages.push({ url, body });
        return new Response(
          JSON.stringify({ ok: true, id: 'msg_fb_1', session_id: createdId, text: body.text }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { router, getCompose } = mountRealChat();
    const box = await screen.findByRole('textbox');
    await waitFor(() => expect(getCompose()).not.toBeNull());

    act(() => {
      expect(getCompose()!.appendLine('send then back at once')).toBe(true);
    });
    await waitFor(() => expect(box.textContent ?? '').toContain('send then back at once'));
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(['attach'], 'fastback.txt', { type: 'text/plain' })] },
    });
    await screen.findByText('fastback.txt');

    // Intercept the adoption navigation synchronously inside router.subscribe BEFORE React commits
    // /chat/ses_fastback_send, simulating a phone Back tap in the exact transition window.
    const unsub = router.subscribe((state) => {
      if (state.location.pathname === `/chat/${createdId}`) {
        unsub();
        void router.navigate('/projects');
      }
    });

    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await act(async () => {
      resolveCreate(
        new Response(JSON.stringify(createdRow), { status: 201, headers: { 'Content-Type': 'application/json' } }),
      );
    });

    await waitFor(() => expect(sentMessages.length).toBe(1));
    expect(router.state.location.pathname).toBe('/projects');
    expect(bootstrapCalls).toEqual([]);
    expect(peekAdoptedSession(createdId)).toBeNull();
    expect(sentMessages[0].body.text).toBe('send then back at once');
    const content = sentMessages[0].body.content as { attachments?: Array<{ token: string }> } | undefined;
    expect(content?.attachments?.[0]?.token).toBe('att_fb_1');
  });

  it('keeps an untouched empty topic instead of discarding when reading kept voice takes fails', async () => {
    const discardUrls: string[] = [];
    const createdRow = makeSession('ses_voice_read_fail', {
      visibility: 'foreground',
      partner: undefined,
      metadata: { opened_empty_by: 'local', opened_empty_token: 'tok_vrf' },
    });

    vi.spyOn(voiceTakeStore, 'readVoiceTakes').mockRejectedValue(new Error('IndexedDB unavailable'));

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/sessions') && method === 'POST') {
        return new Response(JSON.stringify(createdRow), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/api/sessions/ses_voice_read_fail/bootstrap')) {
        return new Response(
          JSON.stringify({
            session: createdRow,
            capabilities: { can_chat: true },
            agents: [],
            default_agent_name: null,
            config: { ui: {} },
            messages: [],
            next_after_id: null,
            next_before_id: null,
            turn_state: { foreground: 'idle', background_activities: [] },
            queued: [],
            draft: { text: '', updated_at: null },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/api/sessions/ses_voice_read_fail/empty') && method === 'DELETE') {
        discardUrls.push(url);
        return new Response(JSON.stringify({ ok: true, deleted: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/turn-state')) {
        return new Response(JSON.stringify({ in_flight: false, foreground: 'idle', background_activities: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;

    const { router } = mountRealChat();
    await waitFor(() => expect(router.state.location.pathname).toBe('/chat/ses_voice_read_fail'));
    await screen.findByRole('textbox');

    await act(async () => {
      await router.navigate('/projects');
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40));
    });
    expect(discardUrls).toEqual([]);
  });
});
