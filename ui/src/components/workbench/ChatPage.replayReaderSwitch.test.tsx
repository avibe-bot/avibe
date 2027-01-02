// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import { act, cleanup, render } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  class StubEventSource extends EventTarget {
    readyState = 1;
    close() {}
  }
  (globalThis as unknown as { EventSource: typeof EventSource }).EventSource =
    StubEventSource as unknown as typeof EventSource;
});

import '@/i18n';
import { OWNER_INSTANCE_CAPABILITIES, type SessionInfo } from '@/lib/sessionInfo';
import { DeferredMentionEditor } from './deferredMentionEditor';

const HOME_A = 'hm1.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const HOME_B = 'hm1.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';

const remoteSes = (sub: string, mark: string | null = HOME_A): SessionInfo => ({
  remote: true,
  authenticated: true,
  email: `${sub}@example.com`,
  sub,
  author_id: `remote:${sub}`,
  ...(mark ? { home_mark: mark } : {}),
  instance_kind: 'personal',
  instance_role: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  owns_instance: true,
  authorization_state: 'current',
  session_expires_at: Math.floor(Date.now() / 1000) + 3600,
});

const localSes = (extra: Record<string, unknown> = {}): SessionInfo => ({
  remote: false,
  instance_kind: 'personal',
  instance_role: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  ...extra,
} as SessionInfo);

const row = {
  id: 'sesx',
  scope_id: null,
  project_id: null,
  title: 'T',
  visibility: 'foreground',
  status: 'active',
  pinned: false,
  agent_status: 'idle',
  metadata: {},
  created_at: '2026-12-27T00:00:00Z',
  updated_at: '2026-12-27T00:00:00Z',
  last_active_at: '2026-12-27T00:00:00Z',
};

const json = (v: unknown, status = 200) =>
  new Response(JSON.stringify(v), { status, headers: { 'Content-Type': 'application/json' } });

let serverDraft = '';
let guestMode = false;
let answerSession = true;
let sessionAnswer: SessionInfo = remoteSes('bob');
let sent: Array<{ method: string; url: string; body: string; who: string | null }> = [];
let release: Array<() => void> = [];
let bridge: {
  target: null;
  setTarget: ReturnType<typeof vi.fn>;
  compose: null;
  setCompose: (n: unknown) => void;
  latest?: { appendLine?: (text: string) => boolean };
};

function setDocMark(mark: string | null) {
  document.querySelectorAll('meta[name="avibe-home-mark"]').forEach((el) => el.remove());
  if (mark) {
    const meta = document.createElement('meta');
    meta.name = 'avibe-home-mark';
    meta.content = mark;
    document.head.appendChild(meta);
  }
}

function seedBoot(session: unknown, version: 2 | 3 = 3, homeMark = HOME_A) {
  const rec = version === 3
    ? { version: 3, savedAt: Date.now() - 1000, generation: 0, homeMark, session }
    : { version: 2, savedAt: Date.now() - 1000, generation: 0, session };
  localStorage.setItem('avibe.boot-session.v1', JSON.stringify(rec));
}

function seedAliceMarkedDraft(text = 'ALICE PRIVATE') {
  const key = `avibe.session-draft.v2.${encodeURIComponent(HOME_A)}:${encodeURIComponent('remote:alice')}:sesx`;
  localStorage.setItem(
    key,
    JSON.stringify({
      version: 1,
      text,
      serverUpdatedAt: null,
      dirty: true,
      mutationId: 'm1',
      savedAt: 1,
      homeMark: HOME_A,
      principal: 'remote:alice',
    }),
  );
}

async function mountChat() {
  vi.resetModules();
  const [
    { AuthGuard },
    { ApiProvider },
    { BotsContext },
    { ComposerBridgeContext },
    { DockProvider },
    { ShowPageDragProvider },
    { ToastProvider },
    { UnsavedChangesProvider },
    { WindowManagerProvider },
    { WorkbenchInboxContext },
    { WorkbenchProjectsProvider },
    { ChatPage },
    { DeferredMentionEditor: FreshDeferredEditor },
  ] = await Promise.all([
    import('@/App'),
    import('@/context/ApiContext'),
    import('@/context/BotsContext'),
    import('@/context/ComposerBridgeContext'),
    import('@/context/DockProvider'),
    import('@/context/ShowPageDragProvider'),
    import('@/context/ToastProvider'),
    import('@/context/UnsavedChangesProvider'),
    import('@/context/WindowManagerProvider'),
    import('@/context/WorkbenchInboxContext'),
    import('@/context/WorkbenchProjectsProvider'),
    import('./ChatPage'),
    import('./deferredMentionEditor'),
  ]);
  await FreshDeferredEditor.preload();
  bridge = {
    target: null,
    setTarget: vi.fn(),
    compose: null,
    setCompose: (n: unknown) => {
      bridge.latest = n as { appendLine?: (text: string) => boolean };
    },
  };
  const router = createMemoryRouter(
    [{
      path: '/chat/:sessionId',
      element: (
        <AuthGuard>
          <UnsavedChangesProvider>
            <ChatPage />
          </UnsavedChangesProvider>
        </AuthGuard>
      ),
    }],
    { initialEntries: ['/chat/sesx'] },
  );
  return render(
    <ToastProvider>
      <ApiProvider>
        <ShowPageDragProvider>
          <DockProvider>
            <WindowManagerProvider>
              <WorkbenchProjectsProvider>
                <WorkbenchInboxContext.Provider
                  value={{
                    unreadBySession: {},
                    totalUnread: 0,
                    inboxSessions: [],
                    markSessionReadLocal: vi.fn(),
                    seedSessionUnread: vi.fn(),
                  } as never}
                >
                  <BotsContext.Provider
                    value={{
                      bots: [],
                      statusBySession: {},
                      loaded: true,
                      canManage: true,
                      mainBotUnavailable: false,
                      displayName: (b: { handle: string }) => b.handle,
                      botForHandle: () => undefined,
                      botForSession: () => undefined,
                      refresh: async () => undefined,
                    } as never}
                  >
                    <ComposerBridgeContext.Provider value={bridge as never}>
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
}

const textboxNode = () => document.querySelector('[role="textbox"]') as HTMLElement | null;
const boxText = () => textboxNode()?.textContent ?? '';
const waitMs = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
const typeText = async (t: string) => {
  let ok = false;
  await act(async () => { ok = Boolean(bridge.latest?.appendLine?.(t)); });
  await waitMs(250);
  return ok;
};
const clickSend = async () => {
  const btn = document.querySelector('button[aria-label="Send"]') as HTMLElement | null;
  if (btn) await act(async () => btn.click());
  return Boolean(btn);
};
const releaseSessionAnswer = async () => {
  answerSession = true;
  release.forEach((r) => r());
  release = [];
  await waitMs(900);
};
const mutations = () =>
  sent
    .filter((s) => /messages|draft/.test(s.url))
    .map((s) => ({ method: s.method, endpoint: s.url.split('/').pop(), who: s.who, text: JSON.parse(s.body).text }));

describe('AuthGuard + ChatPage replayed reader switch and marked drafts (zr3Chat TRACE & NODE)', () => {
  beforeEach(async () => {
    for (const name of ['ResizeObserver', 'IntersectionObserver']) {
      vi.stubGlobal(name, class { observe() {} unobserve() {} disconnect() {} });
    }
    if (!('isContentEditable' in HTMLElement.prototype)) {
      Object.defineProperty(HTMLElement.prototype, 'isContentEditable', {
        configurable: true,
        get(this: HTMLElement) { return this.closest('[contenteditable="true"]') !== null; },
      });
    }
    Range.prototype.getBoundingClientRect = () => new DOMRect();
    Range.prototype.getClientRects = () => ({ length: 0, item: () => null, [Symbol.iterator]: [][Symbol.iterator] }) as never;
    await DeferredMentionEditor.preload();
    document.cookie = 'vibe_csrf_token=test-csrf';
    localStorage.clear();
    sessionStorage.clear();
    sent = [];
    release = [];
    answerSession = true;
    serverDraft = '';
    guestMode = false;
    sessionAnswer = remoteSes('bob');
    setDocMark(HOME_A);
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method !== 'GET') {
        sent.push({
          method,
          url,
          body: String(init?.body ?? ''),
          who: new Headers(init?.headers).get('X-Avibe-Origin-Principal'),
        });
      }
      if (url.includes('/api/session') && !url.includes('/api/sessions')) {
        if (!answerSession) await new Promise<void>((r) => release.push(r));
        return json(sessionAnswer);
      }
      if (url.includes('/sesx/bootstrap')) {
        return json({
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
          draft: { text: serverDraft, updated_at: null },
        });
      }
      if (url.includes('/sesx/draft')) {
        if (method === 'PUT' && guestMode) {
          return json({ ok: true, stored: false, draft: { text: '', updated_at: null } });
        }
        if (method === 'PUT') serverDraft = JSON.parse(String(init?.body)).text;
        return json(
          method === 'PUT'
            ? { draft: { text: serverDraft, updated_at: 'r1' } }
            : { text: serverDraft, updated_at: null },
        );
      }
      if (url.includes('/sesx/messages') && method === 'POST') {
        return json(
          {
            id: 'd1',
            session_id: 'sesx',
            text: JSON.parse(String(init?.body)).text,
            type: 'user',
            author: 'user',
            metadata: JSON.parse(String(init?.body)).metadata,
            created_at: 'x',
          },
          201,
        );
      }
      if (url.includes('/sesx/queue')) return json({ queued: [] });
      if (url.includes('/sesx/turn-state')) {
        return json({
          in_flight: false,
          foreground: 'idle',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'connected',
        });
      }
      if (url.endsWith('/api/config')) {
        return json({ mode: 'self_host', setup_state: { needs_setup: false }, ui: {}, agents: {}, platforms: { enabled: [] } });
      }
      return json({});
    }) as never;
  });

  afterEach(() => {
    cleanup();
    setDocMark(null);
  });

  it.each([false, true])(
    'TRACE (guest=%s): Alice marked draft never uploads or sends under Bob cookie after remount',
    async (guest) => {
      guestMode = guest;
      sessionAnswer = remoteSes('bob');
      seedAliceMarkedDraft('ALICE PRIVATE');
      seedBoot(remoteSes('alice'), 3, HOME_A);
      answerSession = false;

      await mountChat();
      await waitMs(400);
      const before = textboxNode();
      expect(before).not.toBeNull();
      // Nothing uploads before /api/session answers.
      expect(mutations()).toEqual([]);

      await releaseSessionAnswer();
      // Page remounted afresh for Bob, composer is empty, nothing uploaded to Bob's draft, and Send sends nothing.
      expect(textboxNode()).not.toBe(before);
      expect(boxText()).toBe('');
      expect(serverDraft).toBe('');
      await clickSend();
      await waitMs(300);
      expect(mutations()).toEqual([]);
    },
  );

  it('OTHER-TYPED & OTHER-SENT v3: typing or sending on Alice replayed page before Bob confirms never saves under Alice or sends under Bob', async () => {
    sessionAnswer = remoteSes('bob');
    seedBoot(remoteSes('alice'), 3, HOME_A);
    answerSession = false;

    mountChat();
    await waitMs(400);
    expect(await typeText('BOB ON ALICE PAGE')).toBe(true);
    await clickSend();
    await waitMs(150);
    await releaseSessionAnswer();

    expect(boxText()).toBe('');
    expect(mutations()).toEqual([]);
    const aliceKeys = Object.keys(localStorage).filter((k) => k.includes('remote%3Aalice'));
    expect(aliceKeys).toEqual([]);
  });

  it('NODE: remounts only when reader actually changes, never on unmarked-to-marked same local reader', async () => {
    // 1. This computer: unmarked local v2 boot record + marked local answer -> SAME DOM node, words kept!
    setDocMark(null);
    sessionAnswer = localSes({ author_id: 'local', home_mark: 'local' });
    seedBoot(localSes({ author_id: 'local' }), 2);
    answerSession = false;

    const localView = await mountChat();
    await waitMs(400);
    const beforeLocal = textboxNode();
    expect(beforeLocal).not.toBeNull();
    expect(await typeText('LOCAL WORDS')).toBe(true);
    await releaseSessionAnswer();
    expect(textboxNode()).toBe(beforeLocal);
    expect(boxText()).toContain('LOCAL WORDS');
    localView.unmount();

    // 2. Remote same person with marked v3 replay -> SAME DOM node!
    localStorage.clear();
    setDocMark(HOME_A);
    sessionAnswer = remoteSes('alice', HOME_A);
    seedBoot(remoteSes('alice', HOME_A), 3, HOME_A);
    answerSession = false;

    const remoteSameView = await mountChat();
    await waitMs(400);
    const beforeRemoteSame = textboxNode();
    expect(beforeRemoteSame).not.toBeNull();
    await releaseSessionAnswer();
    expect(textboxNode()).toBe(beforeRemoteSame);
    remoteSameView.unmount();

    // 3. Remote different home mark -> REMOUNT AFRESH!
    localStorage.clear();
    setDocMark(HOME_A);
    sessionAnswer = remoteSes('alice', HOME_B);
    seedBoot(remoteSes('alice', HOME_A), 3, HOME_A);
    answerSession = false;

    mountChat();
    await waitMs(400);
    const beforeOtherHome = textboxNode();
    expect(beforeOtherHome).not.toBeNull();
    await releaseSessionAnswer();
    expect(textboxNode()).not.toBe(beforeOtherHome);
  });
});
