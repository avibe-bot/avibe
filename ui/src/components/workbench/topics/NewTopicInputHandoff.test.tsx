// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import React, { useRef, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
  if (typeof globalThis.EventSource === 'undefined') {
    class StubEventSource extends EventTarget {
      readyState = 1;
      close() {}
    }
    (globalThis as unknown as { EventSource: typeof StubEventSource }).EventSource = StubEventSource;
  }
});

vi.mock('../LazyNewProjectDialog', () => {
  const Dialog = ({
    onCreated,
    onClose,
  }: {
    onCreated: (project: WorkbenchProject) => void;
    onClose: () => void;
  }) => {
    const [name, setName] = useState('');
    return (
      <div role="dialog" aria-label="New Project">
        <input
          aria-label="Project name"
          autoFocus
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <button
          type="button"
          onClick={() => onCreated({ id: 'proj_created', display_name: name || 'Created' } as WorkbenchProject)}
        >
          Create project
        </button>
        <button type="button" onClick={onClose}>Cancel</button>
      </div>
    );
  };
  return { LazyNewProjectDialog: Object.assign(Dialog, { preload: vi.fn(async () => undefined) }) };
});

import '@/i18n';
import i18n from '@/i18n';
import { ApiProvider, type WorkbenchProject, type WorkbenchSession } from '@/context/ApiContext';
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
import type { Bot } from '@/lib/bots';
import { forgetLocalSnapshots, setLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import { abandonCarriedKeyboard, isKeyboardCarried } from '@/lib/softKeyboard';
import { ChatPage } from '../ChatPage';
import { DeferredMentionEditor } from '../deferredMentionEditor';
import { NewTopicPicker, type NewTopicPickerHandle } from './NewTopicPicker';
import { TopicPlusMenu } from './TopicPlusMenu';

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
  can_manage_projects: true,
  can_use_files: true,
};

const BOTS: Bot[] = [
  {
    handle: 'main',
    display_name: 'Main',
    avatar: null,
    builtin: true,
    session_id: 'ses_main',
    agent_name: 'main',
    role: 'main',
    created_at: '2026-11-01T00:00:00Z',
  } as Bot,
  {
    handle: 'product',
    display_name: 'Product',
    avatar: null,
    builtin: false,
    session_id: 'ses_product',
    agent_name: 'product',
    role: 'product',
    created_at: '2026-11-02T00:00:00Z',
  } as Bot,
];

const BOTS_STATE: BotsState = {
  bots: BOTS,
  statusBySession: {},
  loaded: true,
  listed: true,
  canManage: true,
  mainBotUnavailable: null,
  displayName: (bot) => bot.display_name || bot.handle,
  botForSession: (sid) => BOTS.find((b) => b.session_id === sid) ?? undefined,
  botForHandle: (handle) => BOTS.find((b) => b.handle === handle) ?? undefined,
  refresh: async () => undefined,
};

const makeSession = (id: string, overrides: Partial<WorkbenchSession> = {}): WorkbenchSession =>
  ({
    id,
    scope_id: null,
    project_id: null,
    title: id === 'ses_old' ? 'Old Chat' : '',
    visibility: 'topic',
    partner: 'main',
    status: 'active',
    pinned: false,
    agent_status: 'idle',
    agent_name: 'codex',
    agent_backend: 'codex',
    metadata: { opened_empty_by: 'local', opened_empty_token: `tok_${id}` },
    created_at: '2026-12-30T00:00:00Z',
    updated_at: '2026-12-30T00:00:00Z',
    last_active_at: '2026-12-30T00:00:00Z',
    ...overrides,
  }) as WorkbenchSession;

const jsonRes = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

const visibleText = (el: HTMLElement | null) => (el?.textContent ?? '').replace(/\u200B/g, '');

describe('after the plus, typed letters, pastes, and files go into the new topic instead of the old chat', () => {
  const realFetch = globalThis.fetch;

  beforeEach(async () => {
    vi.useRealTimers();
    abandonCarriedKeyboard();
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
    await forgetLocalSnapshots();
    setLocalSnapshotPrincipal('local');
    document.cookie = 'vibe_csrf_token=test-csrf';
    await i18n.changeLanguage('en');
  });

  afterEach(async () => {
    abandonCarriedKeyboard();
    cleanup();
    globalThis.fetch = realFetch;
    await forgetLocalSnapshots();
    vi.restoreAllMocks();
  });

  function mountShell({
    createSessionImpl,
    holdNewRoute = true,
    variant = 'sidebar',
  }: {
    createSessionImpl?: (body: Record<string, unknown>) => Promise<Response>;
    holdNewRoute?: boolean;
    variant?: 'sidebar' | 'phone';
  } = {}) {
    const oldSession = makeSession('ses_old');
    const draftPuts: Array<{ sessionId: string; text: string }> = [];
    const sentMessages: Array<{ sessionId: string; text: string }> = [];
    const uploadedAttachments: Array<{ sessionId: string }> = [];
    const discardedEmptySessions: string[] = [];
    const createdPayloads: Array<Record<string, unknown>> = [];
    const sessionsById = new Map<string, WorkbenchSession>([['ses_old', oldSession]]);
    let createdSeq = 0;

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.includes('/api/sessions') && method === 'POST' && !url.includes('/messages') && !url.includes('/attachments') && !url.includes('/empty')) {
        const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
        createdPayloads.push(body);
        if (createSessionImpl) return createSessionImpl(body);
        createdSeq += 1;
        const created = makeSession(`top_created_${createdSeq}`, {
          partner: (body.partner as string | null) ?? null,
          project_id: (body.project_id as string | null) ?? null,
        });
        sessionsById.set(created.id, created);
        // Keep creation pending slightly so the composer stays on `/chat/__new_1` first.
        return new Promise<Response>((resolve) => setTimeout(() => resolve(jsonRes(created)), 30));
      }

      const bootstrapMatch = url.match(/\/api\/sessions\/([^/?]+)\/bootstrap/);
      if (bootstrapMatch) {
        const sid = decodeURIComponent(bootstrapMatch[1]);
        const sess = sessionsById.get(sid) ?? makeSession(sid);
        return jsonRes({
          session: sess,
          capabilities: { can_chat: true },
          agents: [{ name: 'codex', backend: 'codex', enabled: true }],
          default_agent_name: 'codex',
          config: { ui: {} },
          messages: [],
          queued: [],
          next_after_id: null,
          next_before_id: null,
          draft: { text: '', updated_at: null },
          turn_state: {
            in_flight: false,
            foreground: 'idle',
            native_turn_started: false,
            pending_input_count: 0,
            background_activities: [],
            pending_activity_output_count: 0,
            connection: 'connected',
          },
        });
      }

      const draftMatch = url.match(/\/api\/sessions\/([^/?]+)\/draft/);
      if (draftMatch && method === 'PUT') {
        const sid = decodeURIComponent(draftMatch[1]);
        const body = init?.body ? JSON.parse(String(init.body)) as { text?: string } : {};
        draftPuts.push({ sessionId: sid, text: body.text ?? '' });
        return jsonRes({ ok: true });
      }

      const msgMatch = url.match(/\/api\/sessions\/([^/?]+)\/messages/);
      if (msgMatch && method === 'POST') {
        const sid = decodeURIComponent(msgMatch[1]);
        const body = init?.body ? JSON.parse(String(init.body)) as { text?: string } : {};
        sentMessages.push({ sessionId: sid, text: body.text ?? '' });
        return jsonRes({ ok: true, id: 'm_1' });
      }

      const attMatch = url.match(/\/api\/sessions\/([^/?]+)\/attachments/);
      if (attMatch && method === 'POST') {
        const sid = decodeURIComponent(attMatch[1]);
        uploadedAttachments.push({ sessionId: sid });
        return jsonRes({ token: 'tok_att', url: '/media/att', name: 'file.txt', mime: 'text/plain', size: 3, kind: 'file' });
      }

      const emptyMatch = url.match(/\/api\/sessions\/([^/?]+)\/empty/);
      if (emptyMatch && (method === 'DELETE' || method === 'POST')) {
        discardedEmptySessions.push(decodeURIComponent(emptyMatch[1]));
        return jsonRes({ ok: true, deleted: true });
      }

      if (url.includes('/api/asr/status')) return jsonRes({ available: false });
      if (url.includes('/api/agents')) return jsonRes({ ok: true, agents: [{ name: 'codex', backend: 'codex', enabled: true }], default_agent_name: 'codex' });
      if (url.includes('/api/projects')) return jsonRes({ projects: [], sessions: {} });
      if (url.includes('/api/sessions/ses_product')) return jsonRes({ ok: true, session: makeSession('ses_product', { partner: 'product' }) });
      return jsonRes({ ok: true });
    }) as typeof fetch;

    const holdNewRouteRef = { current: holdNewRoute };
    let releaseNewRoute: (() => void) | null = null;
    const onProjectCreated = vi.fn();

    function SidebarAndChat() {
      const projectPickerRef = useRef<NewTopicPickerHandle>(null);
      const [createdProject, setCreatedProject] = useState<WorkbenchProject | null>(null);
      return (
        <div>
          <aside>
            <TopicPlusMenu
              variant={variant}
              onProjectCreated={(project) => {
                setCreatedProject(project);
                onProjectCreated(project);
              }}
            />
            <button
              type="button"
              data-testid="project-plus"
              onClick={(event) =>
                projectPickerRef.current?.open({
                  project: createdProject ?? { id: 'proj_a', display_name: 'Avibe' },
                  anchor: event.currentTarget,
                })}
            >
              Project plus
            </button>
            <NewTopicPicker ref={projectPickerRef} presentation="popover" />
          </aside>
          <ChatPage />
        </div>
      );
    }

    const wrap = (node: React.ReactNode) => (
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'local',
          instanceRole: 'owner',
          capabilities: FULL_CAPABILITIES,
          readerPrincipal: 'local',
          reviseLatest: false,
          letters: false,
        }}
      >
        <UnsavedChangesProvider>{node}</UnsavedChangesProvider>
      </InstanceAuthorizationContext.Provider>
    );

    const router = createMemoryRouter(
      [{ path: '/chat/:sessionId', element: wrap(<SidebarAndChat />) }],
      { initialEntries: ['/chat/ses_old'] },
    );
    const origNavigate = router.navigate.bind(router);
    router.navigate = ((to: Parameters<typeof origNavigate>[0], opts?: Parameters<typeof origNavigate>[1]) => {
      if (holdNewRouteRef.current && typeof to === 'string' && to.startsWith('/chat/__new_')) {
        releaseNewRoute = () => {
          holdNewRouteRef.current = false;
          void origNavigate(to, opts);
        };
        return Promise.resolve();
      }
      return origNavigate(to, opts);
    }) as typeof router.navigate;

    const emptyInbox = {
      unreadBySession: {},
      totalUnread: 0,
      inboxSessions: [],
      markSessionReadLocal: vi.fn(),
      seedSessionUnread: vi.fn(),
    } as unknown as InboxState;

    const bridge = {
      target: null,
      setTarget: vi.fn(),
      compose: null,
      setCompose: vi.fn() as unknown as (next: ComposeTarget | null) => void,
    };

    const view = render(
      <ToastProvider>
        <ApiProvider>
          <BotsContext.Provider value={BOTS_STATE}>
            <WorkbenchInboxContext.Provider value={emptyInbox}>
              <WorkbenchProjectsProvider>
                <WindowManagerProvider>
                  <DockProvider enabled={false}>
                    <ShowPageDragProvider>
                      <ComposerBridgeContext.Provider value={bridge}>
                        <RouterProvider router={router} />
                      </ComposerBridgeContext.Provider>
                    </ShowPageDragProvider>
                  </DockProvider>
                </WindowManagerProvider>
              </WorkbenchProjectsProvider>
            </WorkbenchInboxContext.Provider>
          </BotsContext.Provider>
        </ApiProvider>
      </ToastProvider>,
    );

    const release = () => {
      act(() => {
        releaseNewRoute?.();
      });
    };

    return {
      view,
      router,
      release,
      draftPuts,
      sentMessages,
      uploadedAttachments,
      discardedEmptySessions,
      createdPayloads,
      onProjectCreated,
      editor: () => document.querySelector<HTMLElement>('[contenteditable="true"]'),
    };
  }

  it('keeps typed letters and Enter out of the old chat and puts them into the new topic input with the cursor behind them', async () => {
    const h = mountShell({ holdNewRoute: true });
    await waitFor(() => expect(h.editor()).toBeTruthy());
    const oldEditor = h.editor()!;
    act(() => oldEditor.focus());

    // Press + beside 话题 and pick partner "product".
    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace);

    // The new page has not drawn yet — the old chat is still mounted under the user's hand.
    expect(document.body.contains(oldEditor)).toBe(true);
    expect(isKeyboardCarried()).toBe(true);
    const carrier = document.activeElement as HTMLTextAreaElement;
    expect(carrier.tagName).toBe('TEXTAREA');

    // Type and press Enter during the gap, and click the full-window shield instead of the old chat.
    carrier.value = 'hello world';
    const enterEvent = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true });
    carrier.dispatchEvent(enterEvent);
    expect(enterEvent.defaultPrevented).toBe(true);
    const shield = document.querySelector<HTMLElement>('[data-keyboard-carrier-shield="true"]')!;
    expect(shield).toBeTruthy();
    fireEvent.mouseDown(shield);
    expect(document.activeElement).toBe(carrier);
    expect(visibleText(oldEditor)).toBe('');
    expect(h.sentMessages).toEqual([]);
    expect(h.draftPuts.filter((d) => d.sessionId === 'ses_old')).toEqual([]);

    // Now the new topic finishes drawing.
    h.release();

    await waitFor(() => {
      const nextEditor = h.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor);
      expect(visibleText(nextEditor)).toBe('hello world');
    });

    const newEditor = h.editor()!;
    expect(document.activeElement).toBe(newEditor);
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    // Caret sits behind the carried text.
    const sel = window.getSelection();
    expect(newEditor.contains(sel?.anchorNode ?? null)).toBe(true);
    expect(sel?.isCollapsed).toBe(true);
    expect(sel?.anchorOffset).toBe('hello world'.length);

    expect(h.sentMessages).toEqual([]);
    expect(h.draftPuts.filter((d) => d.sessionId === 'ses_old')).toEqual([]);
  });

  it('absorbs files dropped or pasted during the hand-over on the shield so nothing reaches the old chat', async () => {
    const h = mountShell({ holdNewRoute: true });
    await waitFor(() => expect(h.editor()).toBeTruthy());
    const oldEditor = h.editor()!;

    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace);

    const shield = document.querySelector<HTMLElement>('[data-keyboard-carrier-shield="true"]')!;
    const carrier = document.activeElement as HTMLTextAreaElement;
    expect(shield).toBeTruthy();
    expect(carrier.tagName).toBe('TEXTAREA');

    // 1. Drop a file onto the shield covering the old chat -> does nothing, never reaches old chat.
    const dropped = new File(['drop'], 'dropped.txt', { type: 'text/plain' });
    const dropEvent = new Event('drop', { bubbles: true, cancelable: true }) as DragEvent;
    Object.defineProperty(dropEvent, 'dataTransfer', {
      value: { types: ['Files'], files: [dropped] },
    });
    shield.dispatchEvent(dropEvent);
    expect(dropEvent.defaultPrevented).toBe(true);

    // 2. Paste a file while the carrier holds focus -> prevented, never reaches old chat.
    const pasted = new File(['paste'], 'pasted.txt', { type: 'text/plain' });
    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: { files: [pasted], items: [] },
    });
    carrier.dispatchEvent(pasteEvent);
    expect(pasteEvent.defaultPrevented).toBe(true);

    // Zero attachments uploaded to or staged on the old chat.
    expect(h.uploadedAttachments).toEqual([]);
    expect(screen.queryByText('dropped.txt')).toBeNull();
    expect(screen.queryByText('pasted.txt')).toBeNull();

    // Release the new topic -> shield is gone, page is clean and usable.
    h.release();
    await waitFor(() => {
      const nextEditor = h.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor);
    });
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    expect(h.uploadedAttachments).toEqual([]);
  });

  it('waits for an in-flight Chinese IME composition before handing over to the new topic input', async () => {
    const h = mountShell({ holdNewRoute: true });
    await waitFor(() => expect(h.editor()).toBeTruthy());
    const oldEditor = h.editor()!;

    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace);

    const carrier = document.activeElement as HTMLTextAreaElement;
    carrier.dispatchEvent(new CompositionEvent('compositionstart', { data: '' }));
    carrier.value = 'nihao';

    // New topic mounts while composition is still open.
    h.release();
    await waitFor(() => {
      const nextEditor = h.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor);
    });

    // Focus must stay on the carrier until composition finishes.
    expect(document.activeElement).toBe(carrier);
    expect(visibleText(h.editor())).toBe('');

    // User picks the Chinese candidate -> composition commits into the new topic input.
    act(() => {
      carrier.value = '你好世界';
      carrier.dispatchEvent(new CompositionEvent('compositionend', { data: '你好世界' }));
    });

    await waitFor(() => {
      expect(visibleText(h.editor())).toBe('你好世界');
    });
    expect(document.activeElement).toBe(h.editor());
    expect(isKeyboardCarried()).toBe(false);
  });

  it('saves buffered IME text onto the adopted session and keeps the topic when leaving after adoption clears the pending entry', async () => {
    const h = mountShell({ holdNewRoute: true });
    await waitFor(() => expect(h.editor()).toBeTruthy());
    const oldEditor = h.editor()!;

    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace);

    const carrier = document.activeElement as HTMLTextAreaElement;
    carrier.dispatchEvent(new CompositionEvent('compositionstart', { data: '' }));
    carrier.value = '未提交草稿';

    // Mount `/chat/__new_1`, then let POST /api/sessions resolve so ChatPage adopts `/chat/top_created_1`
    // and calls `clearAdoptedSession('top_created_1')` while composition is still active.
    h.release();
    await waitFor(() => {
      expect(h.router.state.location.pathname).toBe('/chat/top_created_1');
      const nextEditor = h.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor);
    });
    expect(document.activeElement).toBe(carrier);
    expect(isKeyboardCarried()).toBe(true);

    // Browser Back arrives before compositionend: onAbandon must still save the draft to top_created_1
    // and keep the leave effect from discarding top_created_1 as empty.
    act(() => {
      window.dispatchEvent(new PopStateEvent('popstate'));
      void h.router.navigate('/chat/ses_old');
    });
    await waitFor(() => {
      expect(h.draftPuts).toContainEqual({ sessionId: 'top_created_1', text: '未提交草稿' });
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 40));
    });
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    expect(h.discardedEmptySessions).not.toContain('top_created_1');
  });

  it('preserves typed text on Escape before mount and keeps the page usable', async () => {
    const h1 = mountShell({ holdNewRoute: true });
    await waitFor(() => expect(h1.editor()).toBeTruthy());
    const oldEditor1 = h1.editor()!;

    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace1 = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace1);

    const carrier1 = document.activeElement as HTMLTextAreaElement;
    carrier1.value = 'saved across escape';
    act(() => {
      carrier1.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true }));
    });
    expect(isKeyboardCarried()).toBe(false);
    expect(document.body.contains(carrier1)).toBe(false);

    h1.release();
    await waitFor(() => {
      const nextEditor = h1.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor1);
      expect(visibleText(nextEditor)).toBe('saved across escape');
    });
  });

  it('preserves typed text and drops the shield when topic creation fails', async () => {
    const h2 = mountShell({
      holdNewRoute: true,
      createSessionImpl: async () => jsonRes({ error: 'server exploded' }, 500),
    });
    await waitFor(() => expect(h2.editor()).toBeTruthy());
    const oldEditor2 = h2.editor()!;

    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace2 = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace2);

    const carrier2 = document.activeElement as HTMLTextAreaElement;
    carrier2.value = 'kept on create error';
    h2.release();

    await waitFor(() => {
      const nextEditor = h2.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor2);
      expect(visibleText(nextEditor)).toBe('kept on create error');
      expect(screen.getByRole('alert')).toBeTruthy();
    });
    expect(document.activeElement).toBe(h2.editor());
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
  });

  it('works from a Project plus and does not interfere when choosing New Project first', async () => {
    const h = mountShell({ holdNewRoute: true });
    await waitFor(() => expect(h.editor()).toBeTruthy());
    const oldEditor = h.editor()!;

    // 1. Open top + and choose "New Project" first: no carrier should trap the dialog input.
    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const newProjectRow = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-project-row]')!);
    fireEvent.click(newProjectRow);
    expect(isKeyboardCarried()).toBe(false);

    const nameInput = await waitFor(() => screen.getByLabelText('Project name') as HTMLInputElement);
    fireEvent.change(nameInput, { target: { value: 'Alpha' } });
    expect(nameInput.value).toBe('Alpha');
    fireEvent.click(screen.getByText('Create project'));
    expect(h.onProjectCreated).toHaveBeenCalledWith(expect.objectContaining({ id: 'proj_created' }));

    // 2. Press the Project's + and pick a partner, typing immediately before the topic draws.
    fireEvent.click(screen.getByTestId('project-plus'));
    const productFace = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace);

    const carrier = document.activeElement as HTMLTextAreaElement;
    expect(carrier.tagName).toBe('TEXTAREA');
    carrier.value = 'in project alpha';
    expect(visibleText(oldEditor)).toBe('');

    h.release();
    await waitFor(() => {
      const nextEditor = h.editor();
      expect(nextEditor).toBeTruthy();
      expect(nextEditor).not.toBe(oldEditor);
      expect(visibleText(nextEditor)).toBe('in project alpha');
    });
    expect(h.createdPayloads.at(-1)).toMatchObject({ partner: 'product', project_id: 'proj_created' });
  });

  it('hands focus directly from the carrier to the new topic input from the phone sheet without dropping to body', async () => {
    const h = mountShell({ holdNewRoute: true, variant: 'phone' });
    await waitFor(() => expect(h.editor()).toBeTruthy());
    const oldEditor = h.editor()!;

    fireEvent.click(document.querySelector('[data-topics-plus]')!);
    const productFace = await waitFor(() => document.querySelector<HTMLElement>('[data-new-topic-with="product"]')!);
    fireEvent.click(productFace);

    const carrier = document.activeElement as HTMLTextAreaElement;
    expect(carrier.tagName).toBe('TEXTAREA');
    carrier.value = 'phone hello';

    // Track focus transitions across hand-over: focus must move directly to the new
    // contenteditable editor without ever passing through document.body.
    const focusouts: Array<{ target: Element | null; relatedTarget: EventTarget | null }> = [];
    const onFocusOut = (event: FocusEvent) => {
      focusouts.push({ target: event.target as Element | null, relatedTarget: event.relatedTarget });
    };
    document.addEventListener('focusout', onFocusOut, true);
    try {
      h.release();
      await waitFor(() => {
        const nextEditor = h.editor();
        expect(nextEditor).toBeTruthy();
        expect(nextEditor).not.toBe(oldEditor);
        expect(visibleText(nextEditor)).toBe('phone hello');
      });
    } finally {
      document.removeEventListener('focusout', onFocusOut, true);
    }

    const newEditor = h.editor()!;
    expect(document.activeElement).toBe(newEditor);
    const carrierBlur = focusouts.find((entry) => entry.target === carrier);
    expect(carrierBlur?.relatedTarget).toBe(newEditor);
  });
});
