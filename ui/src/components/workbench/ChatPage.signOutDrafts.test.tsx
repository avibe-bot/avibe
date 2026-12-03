/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';

import { act, cleanup, render, waitFor } from '@testing-library/react';
import { useEffect } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { SessionRuntimeState, VibeAgentBrief, WorkbenchSession } from '../../context/ApiContext';
import { ApiProvider, useApi } from '../../context/ApiContext';
import { SessionDraftLocalCache } from '../../lib/sessionDraftLocalCache';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import type { ComposerProps } from './Composer';

const mocks = vi.hoisted(() => ({
  composer: null as ComposerProps | null,
  api: null as ReturnType<typeof useApi> | null,
  showToast: vi.fn(),
  inbox: { unreadBySession: {} as Record<string, number>, markRead: vi.fn() },
  capabilities: {
    can_chat: true,
    can_manage_instance: false,
    can_use_show_pages: true,
    can_use_system: false,
    can_use_vault_secrets: false,
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast: mocks.showToast }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities, readerPrincipal: 'remote:user-a' }),
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: vi.fn(),
}));

vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => false,
  useIsDesktop: () => false,
}));

vi.mock('../../lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../../lib/useFileDrop', () => ({
  useFileDrop: () => ({ dragging: false, handlers: {} }),
}));

vi.mock('../../lib/usePendingVaultRequests', () => ({
  usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn() }),
}));

vi.mock('./useSessionActions', () => ({
  useSessionActions: () => ({
    actions: [],
    archiveDialog: null,
    requestArchive: () => {},
    canArchive: false,
  }),
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: () => null,
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: () => null,
}));

vi.mock('./useShowPageAnnotation', () => ({
  useShowPageAnnotation: () => ({
    state: { enabled: false, mode: 'smart' },
    setIframe: vi.fn(),
    handleIframeLoad: vi.fn(),
    handleShortcutKeyDown: vi.fn(),
    enable: vi.fn(),
    disable: vi.fn(),
    setMode: vi.fn(),
  }),
}));

vi.mock('./Composer', async () => {
  const { useImperativeHandle } = await import('react');
  return {
    Composer: (props: ComposerProps & { ref?: React.Ref<unknown> }) => {
      mocks.composer = props;
      useImperativeHandle(props.ref, () => ({
        restoreUnsent: () => true,
        canRestoreUnsent: () => true,
        withdrawUnsent: () => true,
      }));
      return <div data-testid="composer" />;
    },
  };
});

import { ChatPage } from './ChatPage';

const SESSION = 'sesa';

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const agent = { id: 'agent-vibey', name: 'vibey', backend: 'vibey', model: 'm' } as VibeAgentBrief;

const bootstrapPayload = () => ({
  session: { id: SESSION, title: 'Chat', status: 'active', agent_name: 'vibey', agent_backend: 'vibey' } as WorkbenchSession,
  capabilities: { can_chat: true },
  agents: [agent],
  default_agent_name: 'vibey',
  config: { ui: {} },
  messages: [],
  next_after_id: null,
  next_before_id: null,
  turn_state: idleTurnState,
  queued: [],
  draft: { text: '', updated_at: null },
});

const CaptureApi = () => {
  const api = useApi();
  useEffect(() => {
    mocks.api = api;
  }, [api]);
  return null;
};

const flushRealMacrotasks = async (rounds = 4) => {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
};

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  readyState = MockWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  send = vi.fn();
  close = vi.fn(() => {
    this.readyState = MockWebSocket.CLOSED;
  });
  addEventListener = vi.fn();
  removeEventListener = vi.fn();
}

class MockEventSource {
  addEventListener = vi.fn();
  removeEventListener = vi.fn();
  close = vi.fn();
}

class MockResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
}

beforeEach(async () => {
  window.localStorage.clear();
  await clearLocalSnapshots();
  setLocalSnapshotPrincipal('remote:user-a');
  mocks.composer = null;
  mocks.api = null;
  mocks.showToast.mockReset();
  document.cookie = 'vibe_csrf_token=test-csrf-token; path=/';
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: 'visible',
  });
  vi.stubGlobal('WebSocket', MockWebSocket);
  vi.stubGlobal('EventSource', MockEventSource);
  vi.stubGlobal('ResizeObserver', MockResizeObserver);
});

afterEach(async () => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  await clearLocalSnapshots();
});


const draftPuts = (fetchStub: ReturnType<typeof vi.fn>) => fetchStub.mock.calls.filter(([input, init]) => (
  String(typeof input === 'string' ? input : (input as Request).url).endsWith('/draft')
  && String(init?.method ?? 'GET').toUpperCase() === 'PUT'
));

describe('ChatPage drafts and a sign-out', () => {
  it('writes nothing for a signed-out identity when its autosave timer and unmount flush run, and a remount sends nothing', async () => {
    const fetchStub = vi.fn(async (input: RequestInit | URL | string, init?: RequestInit): Promise<Response> => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : String((input as Request).url);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.includes('/api/csrf-token')) return Response.json({ csrf_token: 'csrf' });
      if (url.includes(`/api/sessions/${SESSION}/bootstrap`)) return Response.json(bootstrapPayload());
      if (/\/api\/sessions\/[^/]+\/draft/.test(url)) {
        // The network is down for every draft request.
        throw new TypeError('Failed to fetch');
      }
      if (url.endsWith('/turn-state')) return Response.json(idleTurnState);
      if (url.endsWith('/activity')) return Response.json({ groups: [] });
      if (url.endsWith('/queue')) return Response.json({ items: [] });
      if (url.includes('/auth/logout') && method === 'POST') return Response.json({ ok: true });
      if (url.includes('/api/session')) return Response.json({ remote: true, authenticated: true, authorization_state: 'current' });
      return Response.json({ ok: true });
    });
    vi.stubGlobal('fetch', fetchStub);
    const cache = new SessionDraftLocalCache(window.localStorage);

    const view = render(
      <MemoryRouter initialEntries={[`/chat/${SESSION}`]}>
        <ApiProvider>
          <CaptureApi />
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatPage />} />
          </Routes>
        </ApiProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(mocks.composer).not.toBeNull());
    act(() => {
      mocks.composer!.onDraftChange?.('unsent before sign-out');
    });
    expect(cache.read(SESSION)).toMatchObject({ text: 'unsent before sign-out', dirty: true });

    // The autosave timer is still pending when the reader signs out.
    await act(async () => {
      await mocks.api!.signOut();
    });
    expect(cache.read(SESSION)).toBeNull();
    const putsAtSignOut = draftPuts(fetchStub).length;

    await new Promise((resolve) => setTimeout(resolve, 700));
    view.unmount();
    await flushRealMacrotasks();
    expect(cache.read(SESSION)).toBeNull();

    render(
      <ApiProvider>
        <CaptureApi />
      </ApiProvider>,
    );
    await flushRealMacrotasks();
    act(() => window.dispatchEvent(new Event('online')));
    await flushRealMacrotasks();

    expect(draftPuts(fetchStub).length).toBe(putsAtSignOut);
    expect(cache.read(SESSION)).toBeNull();
    expect(window.localStorage.getItem('avibe.session-draft.v1.sesa')).toBeNull();
  });
});
