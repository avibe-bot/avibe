/** @vitest-environment jsdom */
import 'fake-indexeddb/auto';
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import type {
  SessionRuntimeState,
  VibeAgentBrief,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { forgetSessionUnacknowledgedSends } from '../../lib/unacknowledgedSends';
import { noteVoiceStatus } from '../../lib/voiceConsent';
import { VoiceTakeKeeper } from '../../lib/voiceTakeKeeper';
import {
  deleteVoiceTake,
  readVoiceTakes,
  saveVoiceTake,
  setVoiceTakeLive,
} from '../../lib/voiceTakeStore';
import { VoiceTranscriptionError } from '../../lib/voiceTranscription';
import { loadVoiceRuntime } from '../../lib/voiceRuntimeLoader';

// End-to-end integration tests across the REAL ChatPage, Compose, Composer,
// useHoldToTalk, VoiceTakeKeeper, voiceTakeStore, PendingVoiceTakes, and
// usePendingSends (only ShowPageVoiceDictation's audio/ASR transport is stubbed,
// backed by the real VoiceTakeKeeper):
//
//  1. Certain refusal (4xx / explicitly retired 502): bubble withdraws, card alone
//     holds the words, and Send from the card (before or after reload) uses a fresh
//     client_message_id.
//  2. Uncertain refusal (503 / lost connection): words stand once at every moment,
//     Send from the card reuses the SAME client_message_id (even after a second
//     hold in between or across a full page reload), and settles cleanly once.
//  3. Server-stored uncertain send: if the home already stored the message before
//     the 503/drop, reload or stream shows the bubble once and retires the card.
//  4. Two quick presses on Send on the kept card never send two messages.

vi.hoisted(() => {
  Range.prototype.getBoundingClientRect = () => new DOMRect();
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  if (typeof globalThis.ResizeObserver === 'undefined') {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
  }
  if (typeof globalThis.IntersectionObserver === 'undefined') {
    globalThis.IntersectionObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof IntersectionObserver;
  }
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: async () => {}, readText: async () => '' },
  });
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: () => ({
      matches: false,
      media: '',
      onchange: null,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
      dispatchEvent() {
        return false;
      },
    }),
  });
});

class PointerEventShim extends MouseEvent {
  pointerId: number;
  pointerType: string;
  constructor(type: string, init: PointerEventInit = {}) {
    super(type, init);
    this.pointerId = init.pointerId ?? 1;
    this.pointerType = init.pointerType ?? 'mouse';
  }
}
if (typeof window !== 'undefined' && typeof window.PointerEvent === 'undefined') {
  Object.defineProperty(window, 'PointerEvent', { configurable: true, value: PointerEventShim });
}

type Deferred<T> = {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
};

const deferred = <T,>(): Deferred<T> => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((ok, no) => {
    resolve = ok;
    reject = no;
  });
  return { promise, resolve, reject };
};

type Post = {
  body: { text: string; metadata: Record<string, unknown> };
  reply: Deferred<Response>;
};

type FakeDictation = {
  id: string;
  done: Promise<string>;
  resolve: (text: string) => void;
  reject: (err: unknown) => void;
  keeper: VoiceTakeKeeper | null;
};

const pipeline = vi.hoisted(() => ({
  takes: [] as FakeDictation[],
  seq: 0,
}));

const mocks = vi.hoisted(() => ({
  api: {
    cancelSession: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    getCachedSessionDraft: vi.fn(),
    getSession: vi.fn(),
    getSessionActivity: vi.fn(),
    getSessionActivityGroup: vi.fn(),
    getSessionBootstrap: vi.fn(),
    getTurnState: vi.fn(),
    getWorkbenchPrefs: vi.fn(),
    listSessionMessages: vi.fn(),
    listSessionQueue: vi.fn(),
    markSessionRead: vi.fn(),
    waitForAgentActivityConfigMutations: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    recoverSessionDraftAfterRejectedSend: vi.fn(),
    reconcileSessionDraftAfterSend: vi.fn(),
    convergeSessionArchived: vi.fn(),
    cacheSessionDraft: vi.fn(),
    setSessionDraft: vi.fn(),
  },
  apiFetch: vi.fn(),
  inbox: {
    unreadBySession: {} as Record<string, number>,
    markRead: vi.fn(),
  },
  events: null as null | {
    onMessageNew?: (message: WorkbenchMessage) => void;
    onMessageUpdated?: (message: WorkbenchMessage) => void;
    onQueueUpdated?: (data: { session_id: string }) => void;
  },
}));

vi.mock('react-i18next', () => ({
  // As i18next does with a code nobody has put into words.
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string }) => (key === 'errors.service_unavailable' ? options?.defaultValue ?? key : key),
    i18n: { language: 'en' },
  }),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/avibeFetch')>()),
  primeCloudToken: vi.fn(),
}));

vi.mock('../../lib/voiceTelemetry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/voiceTelemetry')>()),
  emitVoiceTelemetry: vi.fn(),
}));

vi.mock('../../lib/voiceRecording', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/voiceRecording')>()),
  prewarmVoiceCapture: vi.fn(async () => undefined),
  isVoiceCaptureActive: () => false,
}));

vi.mock('../../lib/showPageVoiceDictation', () => ({
  ShowPageVoiceDictation: class {
    readonly id: string;
    readonly done: Promise<string>;
    private readonly keeper: VoiceTakeKeeper | null;
    private readonly resolveDone: (text: string) => void;
    private readonly rejectDone: (err: unknown) => void;

    private readonly onAudio?: () => void;

    constructor(input: { keep?: { target: string; intent: 'send' | 'insert' }; onAudio?: () => void }) {
      this.id = `take-${++pipeline.seq}`;
      this.onAudio = input.onAudio;
      this.keeper = input.keep ? new VoiceTakeKeeper(this.id, input.keep) : null;
      let res!: (text: string) => void;
      let rej!: (err: unknown) => void;
      this.done = new Promise<string>((ok, no) => {
        res = ok;
        rej = no;
      });
      void this.done.catch(() => undefined);
      this.resolveDone = (text: string) => {
        this.keeper?.transcribed(text);
        res(text);
      };
      this.rejectDone = rej;
      pipeline.takes.push({
        id: this.id,
        done: this.done,
        resolve: this.resolveDone,
        reject: this.rejectDone,
        keeper: this.keeper,
      });
    }

    async start() {
      this.keeper?.begin();
      this.keeper?.segment({ sequence: 0, final: true, durationMs: 2_000 }, new Blob(['wav'], { type: 'audio/wav' }));
      this.onAudio?.();
    }

    finish() {}
    abort() {
      this.keeper?.forget();
      this.rejectDone(new VoiceTranscriptionError('cancelled'));
    }
    shelve() {}
    unshelve() { return true; }
    canRetry() { return true; }
    async retry() { return 'retried'; }
    voiced() { return true; }
    isSilent() { return false; }
    captureClass() { return 'sound' as const; }
    landed() { this.keeper?.forget(); }
    retarget(sessionId: string) { this.keeper?.retarget(sessionId); }
    setSendClientId(clientMessageId: string | undefined) { this.keeper?.setClientMessageId(clientMessageId); }
    detach() {
      void this.done.then(() => undefined, () => undefined).finally(() => this.keeper?.release());
    }
    async setAside() {
      this.keeper?.setAside();
      this.rejectDone(new VoiceTranscriptionError('cancelled'));
      return true;
    }
  },
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => mocks.inbox,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    remote: false,
    instanceRole: 'owner',
    readerPrincipal: 'local',
    reviseLatest: false,
    capabilities: {
      can_chat: true,
      can_manage_instance: false,
      can_use_show_pages: false,
      can_use_system: false,
      can_use_vault_secrets: false,
      can_manage_bots: true,
    },
  }),
}));

const partnerBot = {
  handle: 'cso',
  display_name: 'Security',
  avatar: null,
  role: '',
  session_id: 'ses_cso',
  agent_name: 'claude',
  agent_backend: 'claude',
  model: 'claude-opus',
  reasoning_effort: 'medium',
  status: 'active',
};

vi.mock('../../context/BotsContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/BotsContext')>();
  return {
    ...actual,
    useBots: () => ({
      ...actual.useBots(),
      enabled: true,
      loaded: true,
      listed: true,
      bots: [partnerBot],
      botForSession: (id: string | null | undefined) => (id === partnerBot.session_id ? partnerBot : undefined),
      botForHandle: (handle: string | null | undefined) => (handle === partnerBot.handle ? partnerBot : undefined),
    }),
  };
});

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: () => undefined,
}));

vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));

vi.mock('../../lib/useIsDesktop', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/useIsDesktop')>()),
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
  usePendingVaultRequests: () => ({ requests: [], refresh: vi.fn(), resolveLocal: vi.fn() }),
}));

vi.mock('./ShowPageLaunchControl', () => ({
  ShowPageLaunchControl: () => null,
}));

vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: () => null,
}));

vi.mock('./useSessionActions', () => ({
  useSessionActions: () => ({
    actions: [],
    archiveDialog: null,
    partnerDialog: null,
    requestArchive: () => {},
    canArchive: false,
  }),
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

import { ChatPage } from './ChatPage';
import { DeferredMentionEditor } from './deferredMentionEditor';
import { PendingVoiceTakes } from '../voice/PendingVoiceTakes';
import { describeInRooms, testRoom } from './rooms.testkit';

let room = testRoom('ordinary', 'ses_cso', 'ses_voice_card_503');
let SESSION = room.id;

const defaultAgents: VibeAgentBrief[] = [
  {
    id: 'agt-claude',
    name: 'claude',
    backend: 'claude',
    model: 'claude-opus',
    reasoning_effort: 'medium',
    description: '',
    enabled: true,
    is_default: true,
  },
];

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const makeSession = (): WorkbenchSession => ({
  id: SESSION,
  scope_id: 'scope_voice_card',
  project_id: null,
  title: 'Voice Card Chat',
  agent_id: 'agt-claude',
  agent_name: 'claude',
  agent_backend: 'claude',
  agent_variant: null,
  model: null,
  reasoning_effort: null,
  status: 'active',
  agent_status: 'idle',
  pinned: false,
  workdir: '/work',
  native_session_id: null,
  created_at: '2026-12-31T05:00:00Z',
  updated_at: '2026-12-31T05:00:00Z',
  last_active_at: '2026-12-31T05:00:00Z',
  metadata: {},
  ...room.fields,
});

const makeMsg = (id: string, text: string, extra: Partial<WorkbenchMessage> = {}): WorkbenchMessage => ({
  id,
  scope_id: 'scope_voice_card',
  session_id: SESSION,
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: 'claude',
  text,
  content: {},
  metadata: {},
  created_at: '2026-12-31T05:00:01Z',
  updated_at: '2026-12-31T05:00:01Z',
  delivered_at: '2026-12-31T05:00:01Z',
  read_at: null,
  ...extra,
});

const serverRow = (post: Post, id: string, extra: Partial<WorkbenchMessage> = {}): WorkbenchMessage => makeMsg(id, post.body.text, {
  type: 'user',
  author: 'user',
  source: 'user',
  metadata: post.body.metadata,
  created_at: '2026-12-31T05:05:00Z',
  ...extra,
});

let posts: Post[];
let serverMessages: WorkbenchMessage[];
let serverQueue: WorkbenchMessage[];

const mountChat = () => render(
  <MemoryRouter initialEntries={[`/chat/${SESSION}`]}>
    <Routes>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Routes>
  </MemoryRouter>,
);

const ownBubblesWith = (text: string) =>
  Array.from(document.querySelectorAll<HTMLElement>('[data-own-bubble]')).filter(
    (el) => !el.closest('[aria-hidden="true"]') && (el.textContent ?? '').includes(text),
  );

const queueRowsWith = (text: string) =>
  Array.from(document.querySelectorAll<HTMLElement>('[data-queue-row]')).filter(
    (el) => !el.closest('[aria-hidden="true"]') && (el.textContent ?? '').includes(text),
  );

const keptCardsWith = (text: string) =>
  Array.from(document.querySelectorAll<HTMLElement>('[role="status"]')).filter(
    (el) => (el.textContent ?? '').includes('voice.pending.ready') && (el.textContent ?? '').includes(text),
  );

const visibleCopiesOf = (text: string) =>
  ownBubblesWith(text).length + queueRowsWith(text).length + keptCardsWith(text).length;

const clickCardSend = (text: string) => {
  const card = keptCardsWith(text)[0];
  expect(card).toBeTruthy();
  const btn = Array.from(card!.querySelectorAll('button')).find((b) =>
    (b.textContent ?? '').includes('voice.send'),
  );
  expect(btn).toBeTruthy();
  fireEvent.click(btn!);
};

const holdAndRelease = async (pointerId = 1) => {
  const beforeCount = pipeline.takes.length;
  const box = document.querySelector<HTMLElement>('[data-hold-to-talk="ready"]');
  expect(box).toBeTruthy();
  box!.setPointerCapture = vi.fn();
  box!.releasePointerCapture = vi.fn();
  box!.getBoundingClientRect = () => new DOMRect(0, 700, 390, 96);

  await act(async () => {
    fireEvent(box!, new PointerEvent('pointerdown', {
      bubbles: true,
      button: 0,
      pointerId,
      pointerType: 'mouse',
      clientX: 120,
      clientY: 730,
    }));
  });
  await waitFor(() => expect(pipeline.takes.length).toBeGreaterThan(beforeCount), { timeout: 2_000 });
  const fake = pipeline.takes[pipeline.takes.length - 1]!;
  // Stay past MIN_SPEECH_MS (500 ms) so release finishes and sends instead of ending as too-short.
  await act(async () => {
    await new Promise((r) => setTimeout(r, 550));
  });
  await act(async () => {
    fireEvent(box!, new PointerEvent('pointerup', {
      bubbles: true,
      button: 0,
      pointerId,
      pointerType: 'mouse',
      clientX: 120,
      clientY: 730,
    }));
  });
  return fake;
};

const holdAndSpeak = async (spoken: string, pointerId = 1) => {
  const fake = await holdAndRelease(pointerId);
  await act(async () => {
    fake.resolve(spoken);
    await Promise.resolve();
  });
  return fake;
};

describeInRooms(
  'ChatPage spoken message failure and kept-card Send',
  ['ordinary', 'main', 'topic'],
  'ses_cso',
  (nextRoom) => {
    room = nextRoom;
    SESSION = nextRoom.id;
  },
  (roomKind) => {
  beforeAll(async () => {
    await DeferredMentionEditor.preload();
    await loadVoiceRuntime();
    void PendingVoiceTakes;
  });

  beforeEach(async () => {
    vi.clearAllMocks();
    window.localStorage.clear();
    posts = [];
    pipeline.takes.length = 0;
    serverMessages = [makeMsg('m0', 'Ready for voice.')];
    serverQueue = [];
    mocks.events = null;

    noteVoiceStatus('granted');
    setLocalSnapshotPrincipal('local');
    const existing = await readVoiceTakes();
    for (const take of existing) {
      setVoiceTakeLive(take.id, false);
      await deleteVoiceTake(take.id);
    }

    mocks.api.getSessionBootstrap.mockImplementation(async (requestedSessionId: string) => ({
      session: { ...makeSession(), id: requestedSessionId },
      capabilities: { can_chat: true },
      agents: defaultAgents,
      default_agent_name: 'claude',
      config: { ui: {} },
      messages: requestedSessionId === SESSION ? [...serverMessages] : [],
      next_after_id: null,
      next_before_id: null,
      turn_state: idleTurnState,
      queued: requestedSessionId === SESSION ? [...serverQueue] : [],
      draft: { text: '', updated_at: null },
    }));
    mocks.api.listSessionMessages.mockImplementation(async (requestedSessionId: string) => ({
      messages: requestedSessionId === SESSION ? [...serverMessages] : [],
      next_after_id: null,
      next_before_id: null,
    }));
    mocks.api.listSessionQueue.mockImplementation(async (requestedSessionId: string) => ({
      queued: requestedSessionId === SESSION || requestedSessionId === room.person ? [...serverQueue] : [],
    }));
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({ steer_messages: false });
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
    mocks.api.probeShowPageAccess.mockResolvedValue({ allowed: false });
    mocks.api.onSessionArchived.mockReturnValue(() => undefined);
    mocks.api.connectWorkbenchEvents.mockImplementation((handlers) => {
      mocks.events = handlers;
      return () => undefined;
    });
    mocks.api.getCachedSessionDraft.mockReturnValue(null);
    mocks.api.recoverSessionDraftAfterRejectedSend.mockResolvedValue(undefined);
    mocks.api.reconcileSessionDraftAfterSend.mockResolvedValue(undefined);
    mocks.api.setSessionDraft.mockResolvedValue({ text: '', updated_at: null });
    mocks.apiFetch.mockImplementation((url: unknown, init?: RequestInit) => {
      const path = String(url);
      if (path.includes('/api/asr/status')) {
        return Promise.resolve(Response.json({ available: true, consent: 'granted', app_hold: false }));
      }
      if (path.endsWith(`/sessions/${SESSION}/messages`) && init?.method === 'POST') {
        const reply = deferred<Response>();
        posts.push({ body: JSON.parse(String(init.body)), reply });
        return reply.promise;
      }
      return Promise.resolve(Response.json({}));
    });
  });

  afterEach(async () => {
    cleanup();
    forgetSessionUnacknowledgedSends(SESSION);
    if (room.person !== SESSION) forgetSessionUnacknowledgedSends(room.person);
    const existing = await readVoiceTakes();
    for (const take of existing) {
      setVoiceTakeLive(take.id, false);
      await deleteVoiceTake(take.id);
    }
    clearLocalSnapshots();
    setLocalSnapshotPrincipal(null);
    vi.restoreAllMocks();
  });

  const openChat = async () => {
    const view = mountChat();
    await screen.findByText('Ready for voice.');
    await waitFor(() => expect(document.querySelector('[data-hold-to-talk="ready"]')).toBeTruthy());
    return view;
  };

  // The card of the hold itself, while it finishes or after it was cut.
  const holdCard = () => document.querySelector('[role="dialog"]');

  it('takes the card away when the bubble is drawn, and brings it back with the words when the send fails', async () => {
    await openChat();
    await holdAndSpeak('only once please', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(ownBubblesWith('only once please')).toHaveLength(1);
    expect(holdCard()).toBeNull();

    await act(async () => posts[0]!.reply.resolve(Response.json({ error: 'service_unavailable' }, { status: 503 })));
    await waitFor(() => expect(holdCard()?.textContent).toContain('only once please'));
    expect(ownBubblesWith('only once please')).toHaveLength(0);
  });

  it('keeps the card away when the server\'s own row comes before the answer', async () => {
    await openChat();
    await holdAndSpeak('the row comes first', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const row = serverRow(posts[0]!, 'm-row-first');
    serverMessages.push(row);
    act(() => mocks.events!.onMessageNew!(row as never));
    await waitFor(() => expect(ownBubblesWith('the row comes first')[0]!.closest('[data-message-id]')?.getAttribute('data-message-id')).toBe('m-row-first'));
    expect(holdCard()).toBeNull();
    await act(async () => posts[0]!.reply.resolve(Response.json(row, { status: 201 })));
    expect(holdCard()).toBeNull();
  });

  it('shows the card of the next one while its words are still being found', async () => {
    await openChat();
    await holdAndSpeak('the first went', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const row = serverRow(posts[0]!, 'm-first-went');
    serverMessages.push(row);
    await act(async () => posts[0]!.reply.resolve(Response.json(row, { status: 201 })));
    await waitFor(() => expect(ownBubblesWith('the first went')).toHaveLength(1));

    await holdAndRelease();
    expect(holdCard()).not.toBeNull();
  });

  it('after an uncertain 503 while a second hold runs, keeps the words once, sends from the card with the SAME client id, and settles once', async () => {
    await openChat();

    // Hold #1 finishes transcription and posts POST #1 (kept open while Hold #2 starts).
    await holdAndSpeak('first spoken take', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const firstClientId = String(posts[0]!.body.metadata.client_message_id);

    // While POST #1 is in flight: bubble stands once, no card.
    expect(ownBubblesWith('first spoken take')).toHaveLength(1);
    expect(keptCardsWith('first spoken take')).toHaveLength(0);
    expect(visibleCopiesOf('first spoken take')).toBe(1);
    expect(holdCard()).toBeNull();

    // Hold #2 detaches Hold #1 and finishes while POST #1 is still waiting.
    await holdAndSpeak('second spoken take', 2);

    // POST #1 answers 503 (uncertain: home may have stored it before failing).
    await act(async () => {
      posts[0]!.reply.resolve(Response.json({ error: 'injected_send_failure' }, { status: 503 }));
    });

    // POST #2 goes out right after POST #1 settles and lands cleanly (wiping any single-slot ref).
    await waitFor(() => expect(posts).toHaveLength(2));
    const row2 = serverRow(posts[1]!, 'm-second');
    serverMessages.push(row2);
    await act(async () => {
      posts[1]!.reply.resolve(Response.json(row2, { status: 201 }));
    });

    // Before pressing Send on the card: the words stand ONCE (card only, bubble withdrawn).
    await waitFor(() => expect(keptCardsWith('first spoken take')).toHaveLength(1));
    expect(ownBubblesWith('first spoken take')).toHaveLength(0);
    expect(visibleCopiesOf('first spoken take')).toBe(1);
    expect(document.querySelector('[data-undelivered]')).toBeNull();

    // Press Send on the card: reuses the SAME client_message_id as POST #1, hides card immediately.
    act(() => clickCardSend('first spoken take'));

    await waitFor(() => expect(posts).toHaveLength(3));
    expect(posts[2]!.body.metadata.client_message_id).toBe(firstClientId);
    // In partner rooms (main/topic), steering lands directly in the transcript; in an ordinary chat
    // whose turn just started on POST #2, the in-flight retry stands once in the queue strip.
    if (roomKind === 'ordinary') {
      await waitFor(() => expect(queueRowsWith('first spoken take')).toHaveLength(1));
      expect(ownBubblesWith('first spoken take')).toHaveLength(0);
    } else {
      await waitFor(() => expect(ownBubblesWith('first spoken take')).toHaveLength(1));
      expect(queueRowsWith('first spoken take')).toHaveLength(0);
    }
    expect(keptCardsWith('first spoken take')).toHaveLength(0);
    expect(visibleCopiesOf('first spoken take')).toBe(1);

    // Server answers 201 (deduplicated): single solid bubble, card gone, zero undelivered marks.
    const row1 = serverRow(posts[2]!, 'm-first');
    serverMessages.push(row1);
    await act(async () => {
      posts[2]!.reply.resolve(Response.json(row1, { status: 201 }));
    });

    await waitFor(() => {
      expect(ownBubblesWith('first spoken take')).toHaveLength(1);
      expect(ownBubblesWith('first spoken take')[0]!.closest('[aria-busy="true"]')).toBeNull();
    });
    expect(keptCardsWith('first spoken take')).toHaveLength(0);
    expect(visibleCopiesOf('first spoken take')).toBe(1);
    expect(document.querySelector('[data-undelivered]')).toBeNull();
  });

  it.each([
    ['503 response', (post: Post) => post.reply.resolve(Response.json({ error: 'service_unavailable' }, { status: 503 }))],
    ['lost connection', (post: Post) => post.reply.reject(new Error('Failed to fetch'))],
  ])('across a reload after an uncertain %s, Send from the kept card STILL uses the SAME client id', async (_label, failFirst) => {
    const view = await openChat();

    await holdAndSpeak('survive reload words', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const firstClientId = String(posts[0]!.body.metadata.client_message_id);

    await act(async () => {
      failFirst(posts[0]!);
    });
    // Bubble is withdrawn immediately after the failure.
    await waitFor(() => expect(ownBubblesWith('survive reload words')).toHaveLength(0));
    // Its card says that it was not sent. Nothing says it a second time, least of all in the program's own word.
    for (const words of [/service_unavailable/, /Failed to fetch/, /sendFailed$/]) {
      expect(screen.queryAllByText(words).filter((each) => each.closest('main, [role="alert"]') && !each.closest('[role="dialog"], [role="status"]'))).toEqual([]);
    }

    // Full page reload: unmount detaches the take and clears all in-memory refs.
    view.unmount();
    await openChat();

    await waitFor(() => expect(keptCardsWith('survive reload words')).toHaveLength(1));
    // The band of the page says nothing of a spoken message, so what is kept of it does.
    expect(document.querySelector('[data-voice-unsent]')?.textContent).toBe('voice.interrupted.sendFailed');
    expect(ownBubblesWith('survive reload words')).toHaveLength(0);
    expect(visibleCopiesOf('survive reload words')).toBe(1);

    act(() => clickCardSend('survive reload words'));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body.metadata.client_message_id).toBe(firstClientId);
    expect(visibleCopiesOf('survive reload words')).toBe(1);

    const row = serverRow(posts[1]!, 'm-reloaded');
    serverMessages.push(row);
    await act(async () => {
      posts[1]!.reply.resolve(Response.json(row, { status: 201 }));
    });
    await waitFor(() => expect(ownBubblesWith('survive reload words')).toHaveLength(1));
    expect(keptCardsWith('survive reload words')).toHaveLength(0);
    expect(visibleCopiesOf('survive reload words')).toBe(1);
  });

  it.each([
    ['409 refusal', () => Response.json({ code: 'bot_unavailable' }, { status: 409 })],
    ['502 retired delivery', () => Response.json({ state: 'retired', dispatch_error: 'dispatch_failed' }, { status: 502 })],
  ])('after a certain %s (also with a reload between), drops the bubble and sends from the card with a NEW client id', async (_label, makeRefusal) => {
    const view = await openChat();

    await holdAndSpeak('certain refusal words', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const firstClientId = String(posts[0]!.body.metadata.client_message_id);

    await act(async () => {
      posts[0]!.reply.resolve(makeRefusal());
    });
    await waitFor(() => expect(ownBubblesWith('certain refusal words')).toHaveLength(0));

    // Reload: card alone holds the words.
    view.unmount();
    await openChat();

    await waitFor(() => expect(keptCardsWith('certain refusal words')).toHaveLength(1));
    expect(ownBubblesWith('certain refusal words')).toHaveLength(0);
    expect(visibleCopiesOf('certain refusal words')).toBe(1);

    // Send from the card mints a fresh client_message_id (the refused/retired one is not reused).
    act(() => clickCardSend('certain refusal words'));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body.metadata.client_message_id).not.toBe(firstClientId);
    expect(visibleCopiesOf('certain refusal words')).toBe(1);

    const row = serverRow(posts[1]!, 'm-certain-ok');
    serverMessages.push(row);
    await act(async () => {
      posts[1]!.reply.resolve(Response.json(row, { status: 201 }));
    });
    await waitFor(() => expect(ownBubblesWith('certain refusal words')).toHaveLength(1));
    expect(keptCardsWith('certain refusal words')).toHaveLength(0);
    expect(visibleCopiesOf('certain refusal words')).toBe(1);
  });

  it('clears a preserved uncertain client id if a subsequent Send from the card gets a certain refusal', async () => {
    const view = await openChat();

    await holdAndSpeak('503 then 409 words', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const firstClientId = String(posts[0]!.body.metadata.client_message_id);

    // First attempt: uncertain 503 -> client id preserved across reload.
    await act(async () => {
      posts[0]!.reply.resolve(Response.json({ error: 'proxy_503' }, { status: 503 }));
    });
    await waitFor(() => expect(ownBubblesWith('503 then 409 words')).toHaveLength(0));
    view.unmount();
    await openChat();
    await waitFor(() => expect(keptCardsWith('503 then 409 words')).toHaveLength(1));

    // Second attempt from card: reuses firstClientId, receives certain 502 retired refusal.
    act(() => clickCardSend('503 then 409 words'));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body.metadata.client_message_id).toBe(firstClientId);
    await act(async () => {
      posts[1]!.reply.resolve(Response.json({ state: 'retired', dispatch_error: 'dispatch_failed' }, { status: 502 }));
    });

    // Card comes back alone, and the third attempt uses a fresh client_message_id.
    await waitFor(() => expect(keptCardsWith('503 then 409 words')).toHaveLength(1));
    expect(ownBubblesWith('503 then 409 words')).toHaveLength(0);
    act(() => clickCardSend('503 then 409 words'));
    await waitFor(() => expect(posts).toHaveLength(3));
    expect(posts[2]!.body.metadata.client_message_id).not.toBe(firstClientId);

    const row3 = serverRow(posts[2]!, 'm-503-409-ok');
    serverMessages.push(row3);
    await act(async () => {
      posts[2]!.reply.resolve(Response.json(row3, { status: 201 }));
    });
    await waitFor(() => expect(ownBubblesWith('503 then 409 words')).toHaveLength(1));
  });

  it('never sends two messages when Send on the kept card is pressed twice quickly', async () => {
    await openChat();

    await saveVoiceTake({
      id: 'take-double',
      target: SESSION,
      intent: 'send',
      createdAt: Date.now(),
      updatedAt: Date.now(),
      status: 'transcribed',
      text: 'press twice words',
      segments: [{ sequence: 0, final: true, durationMs: 2_000 }],
    });
    await waitFor(() => expect(keptCardsWith('press twice words')).toHaveLength(1));

    const card = keptCardsWith('press twice words')[0]!;
    const sendButton = Array.from(card.querySelectorAll('button')).find((b) =>
      (b.textContent ?? '').includes('voice.send'),
    )!;

    // Two synchronous presses before the first POST settles (even without Web Locks in jsdom).
    act(() => {
      fireEvent.click(sendButton);
      fireEvent.click(sendButton);
    });

    await waitFor(() => expect(posts).toHaveLength(1));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(posts).toHaveLength(1);
    expect(visibleCopiesOf('press twice words')).toBe(1);

    const row = serverRow(posts[0]!, 'm-once');
    serverMessages.push(row);
    await act(async () => {
      posts[0]!.reply.resolve(Response.json(row, { status: 201 }));
    });
    await waitFor(() => expect(ownBubblesWith('press twice words')).toHaveLength(1));
    expect(posts).toHaveLength(1);
    expect(keptCardsWith('press twice words')).toHaveLength(0);
  });

  it('retires the kept card automatically when the uncertain send turns out to have landed on the server', async () => {
    const view = await openChat();

    await holdAndSpeak('already stored before 503', 1);
    await waitFor(() => expect(posts).toHaveLength(1));

    await act(async () => {
      posts[0]!.reply.resolve(Response.json({ error: 'proxy_503' }, { status: 503 }));
    });
    await waitFor(() => expect(ownBubblesWith('already stored before 503')).toHaveLength(0));

    // Server actually had stored POST #1 before the proxy answered 503:
    // on reload, the real bubble stands once and the kept card is retired automatically.
    serverMessages.push(serverRow(posts[0]!, 'm-already-there'));
    view.unmount();
    await openChat();

    await waitFor(() => expect(ownBubblesWith('already stored before 503')).toHaveLength(1));
    await waitFor(async () => expect(await readVoiceTakes(SESSION)).toHaveLength(0));
    await waitFor(() => expect(keptCardsWith('already stored before 503')).toHaveLength(0));
    expect(ownBubblesWith('already stored before 503')).toHaveLength(1);
    expect(visibleCopiesOf('already stored before 503')).toBe(1);
  });

  it('retires the kept card and resyncs the queue on a 409 retired duplicate replay (unconfirmed/stopped) instead of duplicating', async () => {
    const view = await openChat();

    await holdAndSpeak('unconfirmed retired words', 1);
    await waitFor(() => expect(posts).toHaveLength(1));
    const firstClientId = String(posts[0]!.body.metadata.client_message_id);

    // First POST gets an uncertain 503 after the home actually committed it and later retired it
    // as an unconfirmed row waiting in the queue.
    await act(async () => {
      posts[0]!.reply.resolve(Response.json({ error: 'proxy_503' }, { status: 503 }));
    });
    await waitFor(() => expect(ownBubblesWith('unconfirmed retired words')).toHaveLength(0));
    view.unmount();
    await openChat();
    await waitFor(() => expect(keptCardsWith('unconfirmed retired words')).toHaveLength(1));

    // When the user presses Send on the card before the queue has refreshed, the server replays
    // 409 { duplicate: true, state: 'retired', dispatch_error: 'dispatch_failed' }.
    const unconfirmedRow = makeMsg('d-unconf', 'unconfirmed retired words', {
      type: null as never,
      author: 'user',
      source: 'user',
      state: 'retired',
      unconfirmed: true,
      unsent: true,
      metadata: { input: 'voice', client_message_id: firstClientId },
    });
    serverQueue = [unconfirmedRow];

    act(() => clickCardSend('unconfirmed retired words'));
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]!.body.metadata.client_message_id).toBe(firstClientId);

    await act(async () => {
      posts[1]!.reply.resolve(
        Response.json(
          { id: 'd-unconf', state: 'retired', delivery_state: 'retired', duplicate: true, dispatch_error: 'dispatch_failed' },
          { status: 409 },
        ),
      );
    });

    // The kept card retires cleanly, the queue resyncs to show the unconfirmed row once, and no
    // extra POST is sent.
    await waitFor(() => expect(keptCardsWith('unconfirmed retired words')).toHaveLength(0));
    await waitFor(() => expect(document.querySelector('[data-unconfirmed-row]')).toBeTruthy());
    expect(posts).toHaveLength(2);
    expect(await readVoiceTakes(SESSION)).toHaveLength(0);
  });

  it('never opens the voice take store when messages arrive without a matching kept take, and opens readwrite only on a match', async () => {
    await openChat();
    // Wait for the one-time initial readonly prime to settle.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });

    const txSpy = vi.spyOn(IDBDatabase.prototype, 'transaction');
    const callsForTakes = () =>
      txSpy.mock.calls.filter(([storeNames]) =>
        Array.isArray(storeNames) ? storeNames.includes('takes') : storeNames === 'takes',
      );

    // 1. Many streamed messages and queue updates arrive while there is no kept take with a clientMessageId:
    //    zero IndexedDB transactions (neither readonly nor readwrite).
    for (let i = 1; i <= 12; i += 1) {
      const incoming = makeMsg(`m-stream-${i}`, `streamed line ${i}`, {
        author: i % 2 === 0 ? 'user' : 'agent',
        type: i % 2 === 0 ? 'user' : 'result',
        source: i % 2 === 0 ? 'user' : 'agent',
        metadata: i % 2 === 0 ? { client_message_id: `other-cid-${i}` } : {},
      });
      serverMessages.push(incoming);
      act(() => mocks.events?.onMessageNew?.(incoming));
    }
    await act(async () => {
      mocks.events?.onQueueUpdated?.({ session_id: room.person });
      await new Promise((r) => setTimeout(r, 30));
    });
    expect(mocks.events?.onMessageNew).toBeTypeOf('function');
    expect(screen.getByText('streamed line 12')).toBeTruthy();
    expect(callsForTakes()).toHaveLength(0);

    // 2. Store a kept take with a clientMessageId, then stream unrelated messages: still zero IDB opens.
    await saveVoiceTake({
      id: 'take-indexed',
      target: SESSION,
      intent: 'send',
      createdAt: Date.now(),
      updatedAt: Date.now(),
      status: 'transcribed',
      text: 'waiting for match',
      clientMessageId: 'cid-match-me',
      segments: [{ sequence: 0, final: true, durationMs: 2_000 }],
    });
    await waitFor(() => expect(keptCardsWith('waiting for match')).toHaveLength(1));
    txSpy.mockClear();

    for (let i = 1; i <= 5; i += 1) {
      const unrelated = makeMsg(`m-unrelated-${i}`, `unrelated ${i}`, {
        author: 'user',
        type: 'user',
        source: 'user',
        metadata: { client_message_id: `unrelated-cid-${i}` },
      });
      serverMessages.push(unrelated);
      act(() => mocks.events?.onMessageNew?.(unrelated));
    }
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
    expect(callsForTakes()).toHaveLength(0);

    // 3. When the matching client_message_id arrives, exactly one readwrite transaction retires it,
    //    and further messages open zero transactions again.
    const matched = makeMsg('m-matched', 'waiting for match', {
      author: 'user',
      type: 'user',
      source: 'user',
      metadata: { input: 'voice', client_message_id: 'cid-match-me' },
    });
    serverMessages.push(matched);
    act(() => mocks.events?.onMessageNew?.(matched));

    await waitFor(() => expect(keptCardsWith('waiting for match')).toHaveLength(0));
    const matchRwCalls = callsForTakes().filter(([, mode]) => mode === 'readwrite');
    expect(matchRwCalls).toHaveLength(1);

    // Wait for the post-delete store notification's readonly refresh to settle, then verify
    // subsequent messages again open zero transactions.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
    txSpy.mockClear();
    const afterMatch = makeMsg('m-after-match', 'afterwards', {
      author: 'user',
      type: 'user',
      source: 'user',
      metadata: { client_message_id: 'cid-after' },
    });
    serverMessages.push(afterMatch);
    act(() => mocks.events?.onMessageNew?.(afterMatch));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
    expect(callsForTakes()).toHaveLength(0);
  });
});
