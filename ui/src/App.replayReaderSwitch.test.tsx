/* @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';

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
  (globalThis as unknown as { EventSource: typeof StubEventSource }).EventSource = StubEventSource;
});

import '@/i18n';
import { ApiProvider } from '@/context/ApiContext';
import { BotsContext } from '@/context/BotsContext';
import { ComposerBridgeContext } from '@/context/ComposerBridgeContext';
import { DockProvider } from '@/context/DockProvider';
import { ShowPageDragProvider } from '@/context/ShowPageDragProvider';
import { ToastProvider } from '@/context/ToastProvider';
import { UnsavedChangesProvider } from '@/context/UnsavedChangesProvider';
import { WindowManagerProvider } from '@/context/WindowManagerProvider';
import { WorkbenchInboxContext } from '@/context/WorkbenchInboxContext';
import { WorkbenchProjectsProvider } from '@/context/WorkbenchProjectsProvider';
import { OWNER_INSTANCE_CAPABILITIES, type SessionInfo } from '@/lib/sessionInfo';
import { ChatPage } from '@/components/workbench/ChatPage';
import { DeferredMentionEditor } from '@/components/workbench/deferredMentionEditor';
import { AuthGuard } from './App';

const makeRemoteSession = (sub: string): SessionInfo => ({
  remote: true,
  authenticated: true,
  email: `${sub}@example.com`,
  sub,
  author_id: `remote:${sub}`,
  instance_kind: 'personal',
  instance_role: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  owns_instance: true,
  authorization_state: 'current',
  session_expires_at: Math.floor(Date.now() / 1000) + 3600,
});

const chatRow = {
  id: 'ses_shared',
  scope_id: null,
  project_id: null,
  title: 'Shared browser chat',
  visibility: 'foreground',
  status: 'active',
  pinned: false,
  agent_status: 'idle',
  metadata: {},
  created_at: '2026-12-27T00:00:00Z',
  updated_at: '2026-12-27T00:00:00Z',
  last_active_at: '2026-12-27T00:00:00Z',
};

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

describe('AuthGuard replayed shell reader change', () => {
  let answerSession = false;
  let releaseSession: Array<() => void> = [];
  let activeSub = 'bob';
  let sentBodies: Array<{ method: string; url: string; text: string }> = [];

  beforeEach(async () => {
    for (const name of ['ResizeObserver', 'IntersectionObserver']) {
      vi.stubGlobal(name, class { observe() {} unobserve() {} disconnect() {} });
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
    Range.prototype.getClientRects = () => ({ length: 0, item: () => null, [Symbol.iterator]: [][Symbol.iterator] }) as never;
    await DeferredMentionEditor.preload();

    document.cookie = 'vibe_csrf_token=test-csrf';
    localStorage.clear();
    sessionStorage.clear();
    answerSession = false;
    releaseSession = [];
    activeSub = 'bob';
    sentBodies = [];

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method !== 'GET' && init?.body) {
        try {
          const parsed = JSON.parse(String(init.body)) as { text?: string };
          if (typeof parsed.text === 'string') {
            sentBodies.push({ method, url, text: parsed.text });
          }
        } catch {
          // Ignore non-JSON bodies.
        }
      }
      if (url.includes('/api/session') && !url.includes('/api/sessions')) {
        if (!answerSession) {
          await new Promise<void>((resolve) => releaseSession.push(resolve));
        }
        return jsonResponse(makeRemoteSession(activeSub));
      }
      if (url.includes('/ses_shared/bootstrap')) {
        // Before /api/session confirms Bob, the replayed shell was painted for Alice
        // (receiving Alice's server draft); once Bob is confirmed, Bob's chat has no draft.
        const draftText = answerSession && activeSub === 'bob' ? '' : 'ALICE PRIVATE DRAFT';
        return jsonResponse({
          session: chatRow,
          capabilities: { can_chat: true },
          agents: [],
          default_agent_name: null,
          config: { ui: {} },
          messages: [],
          next_after_id: null,
          next_before_id: null,
          turn_state: { foreground: 'idle', background_activities: [] },
          queued: [],
          draft: { text: draftText, updated_at: draftText ? 'r_alice' : null },
        });
      }
      if (url.includes('/ses_shared/draft')) {
        const draftText = answerSession && activeSub === 'bob' ? '' : 'ALICE PRIVATE DRAFT';
        return jsonResponse(
          method === 'PUT'
            ? { draft: { text: JSON.parse(String(init?.body ?? '{}')).text ?? '', updated_at: 'r1' } }
            : { text: draftText, updated_at: draftText ? 'r_alice' : null },
        );
      }
      if (url.includes('/ses_shared/messages') && method === 'POST') {
        return jsonResponse({ id: 'm1', session_id: 'ses_shared', text: JSON.parse(String(init?.body ?? '{}')).text ?? '', type: 'user', author: 'user', created_at: 'x' }, 201);
      }
      if (url.includes('/ses_shared/queue')) return jsonResponse({ queued: [] });
      if (url.includes('/ses_shared/turn-state')) {
        return jsonResponse({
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
        return jsonResponse({ mode: 'self_host', setup_state: { needs_setup: false }, ui: {}, agents: {}, platforms: { enabled: [] } });
      }
      return jsonResponse({});
    }) as never;
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('remounts a replayed shell afresh when the first live /api/session answer names a different person', async () => {
    // Browser remembers Alice's boot session and paints her open chat/draft before /api/session answers.
    localStorage.setItem(
      'avibe.boot-session.v1',
      JSON.stringify({
        version: 2,
        savedAt: Date.now() - 1000,
        generation: 0,
        session: makeRemoteSession('alice'),
      }),
    );

    const bridge = { target: null, setTarget: vi.fn(), compose: null, setCompose: vi.fn() };
    const router = createMemoryRouter(
      [
        {
          path: '/chat/:sessionId',
          element: (
            <AuthGuard>
              <UnsavedChangesProvider>
                <ChatPage />
              </UnsavedChangesProvider>
            </AuthGuard>
          ),
        },
      ],
      { initialEntries: ['/chat/ses_shared'] },
    );

    render(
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

    const wait = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
    const composerNode = () => document.querySelector('[role="textbox"]') as HTMLElement | null;
    const composerText = () => composerNode()?.textContent ?? '';

    await wait(500);
    const aliceNode = composerNode();
    // Before /api/session answers, the replayed shell painted Alice's draft.
    expect(aliceNode).not.toBeNull();
    expect(composerText()).toContain('ALICE PRIVATE DRAFT');

    // Now /api/session answers that Bob is the signed-in person (with zero manual storage edits).
    answerSession = true;
    releaseSession.forEach((resolve) => resolve());
    releaseSession = [];
    await wait(800);

    // AuthGuard remounted the shell afresh for Bob: new Composer DOM node and Bob's empty draft!
    expect(composerNode()).not.toBe(aliceNode);
    expect(composerText()).toBe('');

    // Clicking Send (if enabled) must never transmit Alice's private draft under Bob's session.
    const sendBtn = document.querySelector('button[aria-label="Send"]') as HTMLButtonElement | null;
    if (sendBtn && !sendBtn.disabled) {
      await act(async () => { sendBtn.click(); });
      await wait(300);
    }
    expect(sentBodies.filter((b) => b.url.includes('/messages'))).toEqual([]);
  });

  it('keeps the replayed shell mounted without clearing the composer when the live answer confirms the same person', async () => {
    activeSub = 'alice';
    localStorage.setItem(
      'avibe.boot-session.v1',
      JSON.stringify({
        version: 2,
        savedAt: Date.now() - 1000,
        generation: 0,
        session: makeRemoteSession('alice'),
      }),
    );
    localStorage.setItem(
      'avibe.session-draft.v1.ses_shared',
      JSON.stringify({
        version: 1,
        text: 'ALICE OWN DRAFT',
        serverUpdatedAt: null,
        dirty: true,
        mutationId: 'm_alice_own',
        savedAt: 1,
      }),
    );

    const bridge = { target: null, setTarget: vi.fn(), compose: null, setCompose: vi.fn() };
    const router = createMemoryRouter(
      [
        {
          path: '/chat/:sessionId',
          element: (
            <AuthGuard>
              <UnsavedChangesProvider>
                <ChatPage />
              </UnsavedChangesProvider>
            </AuthGuard>
          ),
        },
      ],
      { initialEntries: ['/chat/ses_shared'] },
    );

    render(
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

    const wait = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
    const composerNodeBefore = () => document.querySelector('[role="textbox"]');

    await wait(500);
    const nodeBefore = composerNodeBefore();
    expect(nodeBefore?.textContent).toContain('ALICE OWN DRAFT');

    answerSession = true;
    releaseSession.forEach((resolve) => resolve());
    releaseSession = [];
    await wait(800);

    // Same person confirmed -> exact same textbox DOM node remains mounted with Alice's draft.
    expect(composerNodeBefore()).toBe(nodeBefore);
    expect(composerNodeBefore()?.textContent).toContain('ALICE OWN DRAFT');
  });
});
