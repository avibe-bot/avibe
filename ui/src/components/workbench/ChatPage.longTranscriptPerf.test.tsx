/** @vitest-environment jsdom */
import './ChatPage.duplicateKeyGuard';

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  SessionRuntimeState,
  VaultRequest,
  WorkbenchMessage,
  WorkbenchSession,
} from '../../context/ApiContext';
import type { TurnActivityGroupWire } from '../../lib/agentActivity';
import * as localStore from '../../lib/localStore';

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
    sendQueuedNow: vi.fn(),
    mutateConfig: vi.fn(),
    waitForAgentActivityConfigMutations: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    listInbox: vi.fn(),
    markSessionRead: vi.fn(),
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({ unreadBySession: {}, markRead: vi.fn(), inboxSessions: [] }),
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    instanceKind: 'personal',
    capabilities: {
      can_chat: true,
      can_manage_instance: false,
      can_use_show_pages: false,
      can_use_system: false,
      can_use_vault_secrets: false,
    },
  }),
}));

vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({
    bots: [],
    listed: true,
    canManage: false,
    displayName: (b: { display_name?: string; handle: string }) => b.display_name || b.handle,
    botForSession: () => undefined,
    openProfile: vi.fn(),
    setHideDetails: vi.fn(),
  }),
}));

vi.mock('../../context/ComposerBridgeContext', () => ({
  useRegisterComposerTarget: vi.fn(),
}));

vi.mock('../../context/WindowManagerContext', () => ({
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));

vi.mock('../../context/DesktopWindowChromeContext', () => ({
  useDesktopWindowChrome: () => null,
}));

vi.mock('../../apps/useAppLaunch', () => ({
  useAppLaunch: () => vi.fn(),
}));

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => true,
  useIsDesktop: () => true,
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
    requestArchive: vi.fn(),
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

vi.mock('./Composer', () => ({
  Composer: () => null,
}));

import { ChatPage, Transcript } from './ChatPage';
import { TAIL_KEEP_MOUNTED_COUNT } from './useTranscriptRowOffload';

type Deferred<T> = {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason: unknown) => void;
};

const deferred = <T,>(): Deferred<T> => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const makeSession = (id: string): WorkbenchSession => ({
  id,
  scope_id: 'scope-1',
  project_id: 'proj-1',
  title: `Session ${id}`,
  status: 'active',
  agent_id: 'agent-1',
  agent_name: 'vibey',
  agent_display_name: 'Vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: null,
  reasoning_effort: null,
  speed: null,
  workdir: '/tmp/work',
  native_session_id: 'native-1',
  agent_status: 'idle',
  metadata: {},
  created_at: '2026-12-11T00:00:00Z',
  updated_at: '2026-12-11T00:00:00Z',
});

function makeRichMessage(index: number, overrides: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  const isUser = index % 2 === 0;
  const text = isUser
    ? `User turn ${index}: please check **item ${index}** and \`token-${index}\` in the report.`
    : [
        `### Summary for turn ${index}`,
        '',
        `Here is the analysis for **marker-${index}** with [reference link](https://example.com/${index}):`,
        '',
        `- Step A for row ${index}`,
        `- Step B for row ${index}`,
        '',
        '```ts',
        `export const row${index} = ${index};`,
        '```',
      ].join('\n');
  return {
    id: `m${index}`,
    scope_id: 'scope-1',
    session_id: 'ses-long',
    platform: 'avibe',
    author: isUser ? 'user' : 'agent',
    type: isUser ? 'user' : 'result',
    source: isUser ? 'user' : 'agent',
    author_id: null,
    author_name: isUser ? null : 'Vibey',
    native_message_id: null,
    parent_native_message_id: null,
    text,
    content: {},
    metadata: {},
    created_at: new Date(Date.parse('2026-12-11T00:00:00Z') + index * 1000).toISOString(),
    updated_at: new Date(Date.parse('2026-12-11T00:00:00Z') + index * 1000).toISOString(),
    delivered_at: new Date(Date.parse('2026-12-11T00:00:00Z') + index * 1000).toISOString(),
    read_at: null,
    ...overrides,
  };
}

class MockIntersectionObserver {
  static instances: MockIntersectionObserver[] = [];
  callback: IntersectionObserverCallback;
  options?: IntersectionObserverInit;
  observed = new Set<Element>();

  constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
    this.callback = callback;
    this.options = options;
    MockIntersectionObserver.instances.push(this);
  }

  observe(el: Element) {
    this.observed.add(el);
  }

  unobserve(el: Element) {
    this.observed.delete(el);
  }

  disconnect() {
    this.observed.clear();
  }

  trigger(entries: Array<{ target: Element; isIntersecting: boolean; height: number }>) {
    this.callback(
      entries.map(
        (entry) =>
          ({
            target: entry.target,
            isIntersecting: entry.isIntersecting,
            boundingClientRect: {
              top: 0,
              left: 0,
              right: 800,
              bottom: entry.height,
              width: 800,
              height: entry.height,
              x: 0,
              y: 0,
              toJSON: () => ({}),
            } as DOMRectReadOnly,
          }) as IntersectionObserverEntry,
      ),
      this as unknown as IntersectionObserver,
    );
  }
}

class MockResizeObserver {
  static instances: MockResizeObserver[] = [];
  readonly callback: ResizeObserverCallback;
  readonly observed = new Set<Element>();

  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
    MockResizeObserver.instances.push(this);
  }

  observe(el: Element) {
    this.observed.add(el);
  }

  unobserve(el: Element) {
    this.observed.delete(el);
  }

  disconnect() {
    this.observed.clear();
  }

  triggerWidth(target: Element, width: number) {
    this.callback(
      [
        {
          target,
          contentRect: {
            width,
            height: 800,
            top: 0,
            left: 0,
            right: width,
            bottom: 800,
            x: 0,
            y: 0,
            toJSON: () => ({}),
          } as DOMRectReadOnly,
          borderBoxSize: [],
          contentBoxSize: [],
          devicePixelContentBoxSize: [],
        } as unknown as ResizeObserverEntry,
      ],
      this as unknown as ResizeObserver,
    );
  }
}

describe('Long-chat 300-row DOM offloading & safety invariants', () => {
  const emptyVaultMap = new Map<string, VaultRequest[]>();

  beforeEach(() => {
    MockIntersectionObserver.instances = [];
    MockResizeObserver.instances = [];
    vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);
    vi.stubGlobal('ResizeObserver', MockResizeObserver);
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function setupMeasuredViewport(scroller: HTMLElement) {
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 800 });
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 42000 });
    const content = scroller.querySelector<HTMLElement>('.max-w-\\[1080px\\]');
    if (content) {
      Object.defineProperty(content, 'clientWidth', { configurable: true, value: 960 });
    }
  }

  it('reduces active DOM node count by >=5x on a 300-message chat while keeping every [data-message-id] wrapper and exact measured heights', () => {
    const messages = Array.from({ length: 300 }, (_, i) => makeRichMessage(i));
    const followingTailRef = { current: true };

    const { container } = render(
      <MemoryRouter>
        <Transcript
          messages={messages}
          session={makeSession('ses-long')}
          agentDisplayName="Vibey"
          working={false}
          hasOlder={false}
          loadingOlder={false}
          historyGap={false}
          onLoadOlder={vi.fn()}
          needsLatestReload={false}
          onReloadLatest={vi.fn().mockResolvedValue(true)}
          jumpTarget={null}
          onJumpHandled={vi.fn()}
          highlightedId={null}
          messageFontSize={14}
          onQuickReply={vi.fn()}
          provisionRequestsByMessage={emptyVaultMap}
          onVaultRequestResolved={vi.fn()}
          onQuoteSelection={vi.fn()}
          onAskInNewSession={vi.fn()}
          readOnly={false}
          followingTailRef={followingTailRef}
        />
      </MemoryRouter>,
    );

    const scroller = container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    setupMeasuredViewport(scroller);

    const beforeDomNodes = scroller.querySelectorAll('*').length;
    const allRowsBefore = scroller.querySelectorAll<HTMLElement>('[data-message-id]');
    expect(allRowsBefore.length).toBe(300);

    const observer = MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1];
    expect(observer).toBeDefined();

    // Keep row 10's outer DOM node reference to prove zero outer remount on offload/restore.
    const row10Before = scroller.querySelector<HTMLElement>('[data-message-id="m10"]')!;
    const heightForIndex = (i: number) => 112 + (i % 5) * 24;

    act(() => {
      observer.trigger(
        Array.from(allRowsBefore).map((el, i) => ({
          target: el,
          isIntersecting: i >= 270,
          height: heightForIndex(i),
        })),
      );
    });

    const afterDomNodes = scroller.querySelectorAll('*').length;
    const allRowsAfter = scroller.querySelectorAll<HTMLElement>('[data-message-id]');
    // All 300 [data-message-id] wrappers remain mounted.
    expect(allRowsAfter.length).toBe(300);
    // At least 5x DOM node reduction on a 300-row rich transcript.
    expect(beforeDomNodes / afterDomNodes).toBeGreaterThanOrEqual(5);

    // Row 10 was offloaded with its exact measured height and kept its exact outer DOM element.
    const row10After = scroller.querySelector<HTMLElement>('[data-message-id="m10"]')!;
    expect(row10After).toBe(row10Before);
    const placeholder10 = row10After.querySelector<HTMLElement>('[data-offloaded-body]');
    expect(placeholder10).not.toBeNull();
    expect(placeholder10!.style.height).toBe(`${heightForIndex(10)}px`);
    expect(placeholder10!.style.minHeight).toBe(`${heightForIndex(10)}px`);

    // Newest tail rows (last TAIL_KEEP_MOUNTED_COUNT) are never offloaded.
    for (let i = 300 - TAIL_KEEP_MOUNTED_COUNT; i < 300; i += 1) {
      const tailRow = scroller.querySelector<HTMLElement>(`[data-message-id="m${i}"]`)!;
      expect(tailRow.querySelector('[data-offloaded-body]')).toBeNull();
    }

    // Scrolling row 10 back into the overscan window restores its full Markdown body
    // with the exact same outer [data-message-id] node.
    act(() => {
      observer.trigger([{ target: row10After, isIntersecting: true, height: heightForIndex(10) }]);
    });
    expect(scroller.querySelector<HTMLElement>('[data-message-id="m10"]')).toBe(row10Before);
    expect(row10After.querySelector('[data-offloaded-body]')).toBeNull();
    expect(row10After.textContent).toContain('User turn 10');

    // If the restored row's rendered height changes while mounted (e.g. toggling
    // CodeBlock Wrap Lines), scrolling it away again locks the NEW measured height.
    const updatedHeight = heightForIndex(10) + 140;
    act(() => {
      observer.trigger([{ target: row10After, isIntersecting: false, height: updatedHeight }]);
    });
    const refreshedPlaceholder10 = row10After.querySelector<HTMLElement>('[data-offloaded-body]');
    expect(refreshedPlaceholder10).not.toBeNull();
    expect(refreshedPlaceholder10!.style.height).toBe(`${updatedHeight}px`);
    expect(refreshedPlaceholder10!.style.minHeight).toBe(`${updatedHeight}px`);
  });

  it('synchronously restores offloaded rows on ChatFind match, preserves interactive cards & active selections, and degrades gracefully on print/no-IO', () => {
    const messages = Array.from({ length: 100 }, (_, i) => {
      if (i === 5) {
        return makeRichMessage(5, {
          author: 'agent',
          type: 'result',
          source: 'agent',
          text: 'Please provide $<API_KEY> to continue.',
        });
      }
      if (i === 6) {
        return makeRichMessage(6, {
          author: 'agent',
          type: 'result',
          source: 'agent',
          text: 'Choose next step',
          content: { quick_replies: ['Ship it', 'Wait'] },
        });
      }
      return makeRichMessage(i);
    });
    const followingTailRef = { current: true };
    const baseProps = {
      messages,
      session: makeSession('ses-find'),
      agentDisplayName: 'Vibey',
      working: false,
      hasOlder: false,
      loadingOlder: false,
      historyGap: false,
      onLoadOlder: vi.fn(),
      needsLatestReload: false,
      onReloadLatest: vi.fn().mockResolvedValue(true),
      jumpTarget: null,
      onJumpHandled: vi.fn(),
      highlightedId: null,
      unreadDividerMessageId: 'm8',
      messageFontSize: 14,
      onQuickReply: vi.fn(),
      provisionRequestsByMessage: emptyVaultMap,
      onVaultRequestResolved: vi.fn(),
      onQuoteSelection: vi.fn(),
      onAskInNewSession: vi.fn(),
      readOnly: false,
      followingTailRef,
    };

    const { container, rerender } = render(
      <MemoryRouter>
        <Transcript {...baseProps} />
      </MemoryRouter>,
    );

    const scroller = container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    setupMeasuredViewport(scroller);
    const observer = MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1];
    const rows = scroller.querySelectorAll<HTMLElement>('[data-message-id]');

    act(() => {
      observer.trigger(
        Array.from(rows).map((el, i) => ({
          target: el,
          isIntersecting: i >= 75,
          height: 120,
        })),
      );
    });

    // Row 11 (plain agent reply) is offloaded.
    expect(scroller.querySelector('[data-message-id="m11"] [data-offloaded-body]')).not.toBeNull();
    // Row 5 ($<API_KEY> secret card), row 6 (unanswered quick replies), and row 8 (unread divider) stay mounted.
    expect(scroller.querySelector('[data-message-id="m5"] [data-offloaded-body]')).toBeNull();
    expect(scroller.querySelector('[data-message-id="m6"] [data-offloaded-body]')).toBeNull();
    expect(scroller.querySelector('[data-message-id="m8"] [data-offloaded-body]')).toBeNull();

    // Activating ChatFind matching row 11 synchronously restores row 11 with its active <mark>.
    rerender(
      <MemoryRouter>
        <Transcript
          {...baseProps}
          find={{
            query: 'marker-11',
            activeMatch: { messageId: 'm11', occurrenceInMessage: 0, globalIndex: 1 },
            matchedMessageIds: new Set(['m11']),
            scrollNonce: 1,
          }}
        />
      </MemoryRouter>,
    );

    const row11 = scroller.querySelector<HTMLElement>('[data-message-id="m11"]')!;
    expect(row11.querySelector('[data-offloaded-body]')).toBeNull();
    expect(row11.querySelector('mark[data-chat-find-mark="active"]')?.textContent).toBe('marker-11');

    // Browser print (`beforeprint`) flushes all offloaded rows synchronously
    // BEFORE `beforeprint` returns so the browser captures full print layout.
    let offloadedDuringBeforePrint = -1;
    const checkSyncPrintRestore = () => {
      offloadedDuringBeforePrint = scroller.querySelectorAll('[data-offloaded-body]').length;
    };
    window.addEventListener('beforeprint', checkSyncPrintRestore);
    try {
      window.dispatchEvent(new Event('beforeprint'));
    } finally {
      window.removeEventListener('beforeprint', checkSyncPrintRestore);
    }
    expect(offloadedDuringBeforePrint).toBe(0);
    expect(scroller.querySelectorAll('[data-offloaded-body]').length).toBe(0);

    // After print ends (`afterprint`), offloading can re-engage without breaking rows.
    act(() => {
      window.dispatchEvent(new Event('afterprint'));
    });

    // A row containing a playing <audio> element stays mounted when scrolled off-screen.
    const row13 = scroller.querySelector<HTMLElement>('[data-message-id="m13"]')!;
    const playingAudio = document.createElement('audio');
    Object.defineProperty(playingAudio, 'paused', { configurable: true, value: false });
    row13.appendChild(playingAudio);
    const observerAfterPrint = MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1];
    act(() => {
      observerAfterPrint.trigger([{ target: row13, isIntersecting: false, height: 120 }]);
    });
    expect(row13.querySelector('[data-offloaded-body]')).toBeNull();
    playingAudio.remove();

    // Toggling a code block's Wrap Lines control keeps that row mounted when scrolled
    // off-screen so the user's wrap override is never discarded; toggling back to default
    // re-enables offloading cleanly.
    const row15 = scroller.querySelector<HTMLElement>('[data-message-id="m15"]')!;
    const wrapBtn15 = row15.querySelector<HTMLButtonElement>('button.vr-code-wrap')!;
    expect(wrapBtn15).not.toBeNull();
    expect(wrapBtn15.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(wrapBtn15);
    expect(wrapBtn15.getAttribute('aria-pressed')).toBe('true');
    expect(row15.querySelector('[data-wrap-override]')).not.toBeNull();
    act(() => {
      observerAfterPrint.trigger([{ target: row15, isIntersecting: false, height: 150 }]);
    });
    expect(row15.querySelector('[data-offloaded-body]')).toBeNull();
    expect(row15.querySelector<HTMLButtonElement>('button.vr-code-wrap')?.getAttribute('aria-pressed')).toBe('true');

    // Toggling Wrap Lines back to default clears data-wrap-override so row 15 can offload again.
    fireEvent.click(row15.querySelector<HTMLButtonElement>('button.vr-code-wrap')!);
    expect(row15.querySelector('[data-wrap-override]')).toBeNull();
    act(() => {
      observerAfterPrint.trigger([{ target: row15, isIntersecting: false, height: 120 }]);
    });
    expect(row15.querySelector<HTMLElement>('[data-offloaded-body]')?.style.height).toBe('120px');

    // Active non-collapsed text selection inside the transcript pauses new offloads.
    const row12 = scroller.querySelector<HTMLElement>('[data-message-id="m12"]')!;
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      anchorNode: row12,
      focusNode: row12,
      containsNode: () => true,
    } as unknown as Selection);
    act(() => {
      observerAfterPrint.trigger([{ target: row12, isIntersecting: false, height: 120 }]);
    });
    expect(row12.querySelector('[data-offloaded-body]')).toBeNull();
  });

  it('never measures [data-offloaded-body] placeholders on message updates or ResizeObserver width changes (remounts real body first, then remeasures)', async () => {
    const rafCallbacks: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      rafCallbacks.push(cb);
      return rafCallbacks.length;
    });
    vi.stubGlobal('cancelAnimationFrame', vi.fn());

    const messages = Array.from({ length: 100 }, (_, i) => makeRichMessage(i));
    const followingTailRef = { current: true };
    const baseProps = {
      session: makeSession('ses-placeholder-guard'),
      agentDisplayName: 'Vibey',
      working: false,
      hasOlder: false,
      loadingOlder: false,
      historyGap: false,
      onLoadOlder: vi.fn(),
      needsLatestReload: false,
      onReloadLatest: vi.fn().mockResolvedValue(true),
      jumpTarget: null,
      onJumpHandled: vi.fn(),
      highlightedId: null,
      messageFontSize: 14,
      onQuickReply: vi.fn(),
      provisionRequestsByMessage: emptyVaultMap,
      onVaultRequestResolved: vi.fn(),
      onQuoteSelection: vi.fn(),
      onAskInNewSession: vi.fn(),
      readOnly: false,
      followingTailRef,
    };

    const { container, rerender } = render(
      <MemoryRouter>
        <Transcript {...baseProps} messages={messages} />
      </MemoryRouter>,
    );

    const scroller = container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    // Use clientHeight=500 (500*1.5=750 -> MIN_OVERSCAN_PX=800) so jsdom's post-mount
    // viewport mock matches the initial observer bucket without recreating the IO on rerender.
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 500 });
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 42000 });
    const content = scroller.querySelector<HTMLElement>('.max-w-\\[1080px\\]')!;
    Object.defineProperty(content, 'clientWidth', { configurable: true, value: 960 });
    const observer = MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1];
    const rows = scroller.querySelectorAll<HTMLElement>('[data-message-id]');

    act(() => {
      observer.trigger(
        Array.from(rows).map((el, i) => ({
          target: el,
          isIntersecting: i >= 75,
          height: 120,
        })),
      );
    });

    const row10 = scroller.querySelector<HTMLElement>('[data-message-id="m10"]')!;
    expect(row10.querySelector('[data-offloaded-body]')?.style.height).toBe('120px');

    // Return a distinct height when row10 is a real mounted body vs when it is a placeholder.
    vi.spyOn(row10, 'getBoundingClientRect').mockImplementation(() => {
      const h = row10.querySelector('[data-offloaded-body]') ? 120 : 284;
      return {
        top: 0,
        left: 0,
        right: 800,
        bottom: h,
        width: 800,
        height: h,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      } as DOMRect;
    });

    // (a) Message reference update while row 10 is offloaded:
    // Reconcile must NOT measure the 120px placeholder; it restores the real body
    // first, and only re-measures the updated real height (284px) on the next rAF.
    const updatedMessages = messages.map((m, idx) =>
      idx === 10
        ? { ...m, text: `${m.text}\n\nExtra expanded lines after edit.` }
        : m,
    );
    rerender(
      <MemoryRouter>
        <Transcript {...baseProps} messages={updatedMessages} />
      </MemoryRouter>,
    );

    // Wait for the microtask reconcile pass that sees the new message reference.
    await act(async () => {
      await Promise.resolve();
    });

    // Real body MUST be mounted now (placeholder cleared, NOT re-locked at 120px).
    expect(row10.querySelector('[data-offloaded-body]')).toBeNull();
    expect(row10.textContent).toContain('Extra expanded lines after edit.');

    // Next rAF measures the real mounted body (284px) and offloads cleanly.
    act(() => {
      const pending = rafCallbacks.splice(0);
      for (const cb of pending) cb(16);
    });
    expect(row10.querySelector<HTMLElement>('[data-offloaded-body]')?.style.height).toBe('284px');

    // (b) ResizeObserver width change while rows are offloaded (even if an IO
    // callback fires before React commits the restored bodies):
    // Must never lock the old placeholder height (284px); restores real bodies
    // and then measures the new real height (360px) on the post-commit rAF.
    const row10RectSpy = vi.spyOn(row10, 'getBoundingClientRect').mockImplementation(() => {
      const h = row10.querySelector('[data-offloaded-body]') ? 284 : 360;
      return {
        top: 0,
        left: 0,
        right: 520,
        bottom: h,
        width: 520,
        height: h,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      } as DOMRect;
    });
    Object.defineProperty(content, 'clientWidth', { configurable: true, value: 520 });
    const ro = MockResizeObserver.instances[MockResizeObserver.instances.length - 1];
    expect(ro).toBeDefined();

    // Fire ResizeObserver AND an immediate IO callback with stale placeholder rect (284px)
    // inside the same act batch before commit.
    act(() => {
      ro.triggerWidth(content, 520);
      observer.trigger([{ target: row10, isIntersecting: false, height: 284 }]);
    });

    // After commit, row 10 MUST be mounted with its real body (never re-locked at 284px).
    expect(row10.querySelector('[data-offloaded-body]')).toBeNull();

    // Post-commit rAF measures the new 360px wrapped height.
    act(() => {
      const pending = rafCallbacks.splice(0);
      for (const cb of pending) cb(32);
    });
    expect(row10.querySelector<HTMLElement>('[data-offloaded-body]')?.style.height).toBe('360px');
    row10RectSpy.mockRestore();
  });

  it('resets offloaded heights and measurement cache when offloading deactivates and re-activates (no stale pre-resize blanks)', () => {
    const messages100 = Array.from({ length: 100 }, (_, i) => makeRichMessage(i));
    const messages30 = messages100.slice(0, 30);
    const followingTailRef = { current: true };
    const baseProps = {
      session: makeSession('ses-active-toggle'),
      agentDisplayName: 'Vibey',
      working: false,
      hasOlder: false,
      loadingOlder: false,
      historyGap: false,
      onLoadOlder: vi.fn(),
      needsLatestReload: false,
      onReloadLatest: vi.fn().mockResolvedValue(true),
      jumpTarget: null,
      onJumpHandled: vi.fn(),
      highlightedId: null,
      messageFontSize: 14,
      onQuickReply: vi.fn(),
      provisionRequestsByMessage: emptyVaultMap,
      onVaultRequestResolved: vi.fn(),
      onQuoteSelection: vi.fn(),
      onAskInNewSession: vi.fn(),
      readOnly: false,
      followingTailRef,
    };

    const { container, rerender } = render(
      <MemoryRouter>
        <Transcript {...baseProps} messages={messages100} />
      </MemoryRouter>,
    );

    const scroller = container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    setupMeasuredViewport(scroller);
    const observer1 = MockIntersectionObserver.instances[MockIntersectionObserver.instances.length - 1];
    const rows = scroller.querySelectorAll<HTMLElement>('[data-message-id]');

    act(() => {
      observer1.trigger(
        Array.from(rows).map((el, i) => ({
          target: el,
          isIntersecting: i >= 75,
          height: 132,
        })),
      );
    });
    expect(scroller.querySelector('[data-message-id="m10"] [data-offloaded-body]')).not.toBeNull();

    // Transition active: true -> false (e.g. Jump to latest shrinks window to <= 60 rows).
    rerender(
      <MemoryRouter>
        <Transcript {...baseProps} messages={messages30} />
      </MemoryRouter>,
    );
    expect(scroller.querySelectorAll('[data-offloaded-body]').length).toBe(0);

    // Transition active: false -> true again (e.g. older history paged back in).
    // Before the fresh IntersectionObserver delivers any callback, ZERO rows may be
    // synchronously blanked with stale heights from the previous activation epoch.
    rerender(
      <MemoryRouter>
        <Transcript {...baseProps} messages={messages100} />
      </MemoryRouter>,
    );
    expect(scroller.querySelectorAll('[data-offloaded-body]').length).toBe(0);
    expect(scroller.querySelector('[data-message-id="m10"]')?.textContent).toContain('User turn 10');
  });
});

describe('Session-switch & older-paging parallelization', () => {
  beforeEach(() => {
    for (const name of ['ResizeObserver', 'IntersectionObserver']) {
      vi.stubGlobal(
        name,
        class {
          observe() {}
          unobserve() {}
          disconnect() {}
        },
      );
    }
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    Element.prototype.scrollIntoView = vi.fn();
    vi.clearAllMocks();
    mocks.api.connectWorkbenchEvents.mockReturnValue(() => {});
    mocks.api.cancelSession.mockResolvedValue({ ok: true });
    mocks.api.getCachedSessionDraft.mockReturnValue(null);
    mocks.api.getSession.mockImplementation((id: string) => Promise.resolve(makeSession(id)));
    mocks.api.getSessionActivityGroup.mockResolvedValue({});
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({});
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    mocks.api.sendQueuedNow.mockResolvedValue({ ok: true, status: 'accepted' });
    mocks.api.mutateConfig.mockResolvedValue({ ui: {} });
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
    mocks.api.onSessionArchived.mockReturnValue(() => {});
    mocks.api.probeShowPageAccess.mockResolvedValue({ status: 'denied', access: null });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('starts getSessionActivity in parallel with getSessionBootstrap on session switch with zero duplicate calls', async () => {
    const SwitchButton = () => {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/chat/session-b')}>
          switch to b
        </button>
      );
    };

    const bootstrapB = deferred<ReturnType<typeof makeBootstrap>>();
    const activityB = deferred<{ groups: TurnActivityGroupWire[] }>();
    const makeBootstrap = (id: string) => ({
      session: makeSession(id),
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: null,
      config: { ui: { show_agent_activity: true } },
      messages: [makeRichMessage(0, { id: `${id}-m0`, session_id: id })],
      next_before_id: null,
      turn_state: idleTurnState,
      queued: [],
      draft: { text: '' },
    });

    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      id === 'session-a' ? Promise.resolve(makeBootstrap('session-a')) : bootstrapB.promise,
    );
    mocks.api.getSessionActivity.mockImplementation((id: string) =>
      id === 'session-a' ? Promise.resolve({ groups: [] }) : activityB.promise,
    );

    render(
      <MemoryRouter initialEntries={['/chat/session-a']}>
        <Routes>
          <Route
            path="/chat/:sessionId"
            element={
              <>
                <SwitchButton />
                <ChatPage />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.api.getSessionActivity).toHaveBeenCalledWith('session-a'));
    mocks.api.getSessionActivity.mockClear();

    fireEvent.click(screen.getByRole('button', { name: 'switch to b' }));

    // Before bootstrapB resolves, getSessionActivity('session-b') MUST already be in flight in parallel.
    await waitFor(() => {
      expect(mocks.api.getSessionBootstrap).toHaveBeenCalledWith('session-b', expect.anything());
      expect(mocks.api.getSessionActivity).toHaveBeenCalledWith('session-b');
    });
    expect(mocks.api.getSessionActivity).toHaveBeenCalledTimes(1);

    await act(async () => {
      bootstrapB.resolve(makeBootstrap('session-b'));
      activityB.resolve({ groups: [] });
    });
    await waitFor(() => expect(screen.getByText(/User turn 0/)).toBeTruthy());

    // Consumed the prefetched activity promise — still exactly 1 call, never a duplicate.
    expect(mocks.api.getSessionActivity).toHaveBeenCalledTimes(1);
  });

  it('discards an activity prefetch superseded by an SSE turn.end during a slow bootstrap', async () => {
    const SwitchButton = () => {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/chat/session-b')}>
          switch to b
        </button>
      );
    };

    let eventHandlers: { onTurnEnd?: (data: { session_id: string }) => void } | null = null;
    mocks.api.connectWorkbenchEvents.mockImplementation((handlers) => {
      eventHandlers = handlers;
      return () => {};
    });

    const bootstrapB = deferred<ReturnType<typeof makeBootstrap>>();
    const makeBootstrap = (id: string) => ({
      session: makeSession(id),
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: null,
      config: { ui: { show_agent_activity: true } },
      messages: [makeRichMessage(0, { id: `${id}-m0`, session_id: id })],
      next_before_id: null,
      turn_state: idleTurnState,
      queued: [],
      draft: { text: '' },
    });

    const staleGroup: TurnActivityGroupWire = {
      id: 'grp-stale',
      open: true,
      status: 'running',
      steps: 1,
      duration_ms: 100,
      anchor_message_id: 'session-b-m0',
      anchor_position: 'before',
      started_at: '2026-12-11T00:00:00Z',
    };
    const freshGroup: TurnActivityGroupWire = {
      id: 'grp-fresh',
      open: false,
      status: 'done',
      steps: 2,
      duration_ms: 500,
      anchor_message_id: 'session-b-m0',
      anchor_position: 'before',
      started_at: '2026-12-11T00:00:00Z',
      ended_at: '2026-12-11T00:00:01Z',
    };

    let bActivityCalls = 0;
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      id === 'session-a' ? Promise.resolve(makeBootstrap('session-a')) : bootstrapB.promise,
    );
    mocks.api.getSessionActivity.mockImplementation((id: string) => {
      if (id === 'session-a') return Promise.resolve({ groups: [] });
      bActivityCalls += 1;
      // Call 1 = early prefetch (stale); later calls = post-turn.end fresh summary.
      return Promise.resolve({ groups: bActivityCalls === 1 ? [staleGroup] : [freshGroup] });
    });

    render(
      <MemoryRouter initialEntries={['/chat/session-a']}>
        <Routes>
          <Route
            path="/chat/:sessionId"
            element={
              <>
                <SwitchButton />
                <ChatPage />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.api.getSessionActivity).toHaveBeenCalledWith('session-a'));
    fireEvent.click(screen.getByRole('button', { name: 'switch to b' }));

    await waitFor(() => expect(bActivityCalls).toBe(1));

    // While bootstrapB is still slow, SSE turn.end settles the turn and refreshes activity.
    act(() => {
      eventHandlers?.onTurnEnd?.({ session_id: 'session-b' });
    });
    await waitFor(() => expect(bActivityCalls).toBe(2));

    // Now slow bootstrapB lands: it MUST discard the stale prefetch (call 1) rather
    // than overwriting the newer settled groups with staleGroup.
    await act(async () => {
      bootstrapB.resolve(makeBootstrap('session-b'));
    });
    await waitFor(() => expect(bActivityCalls).toBeGreaterThanOrEqual(3));
    expect(screen.queryByText('chat.agentActivity.interrupted')).toBeNull();
  });

  it('discards an early prefetch returning an open group when bootstrap settles idle, and clears queued prefetch on trailing turn.end', async () => {
    const SwitchButton = () => {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/chat/session-b')}>
          switch to b
        </button>
      );
    };

    let eventHandlers: { onTurnEnd?: (data: { session_id: string }) => void } | null = null;
    mocks.api.connectWorkbenchEvents.mockImplementation((handlers) => {
      eventHandlers = handlers;
      return () => {};
    });

    const bootstrapB = deferred<ReturnType<typeof makeBootstrap>>();
    const makeBootstrap = (id: string) => ({
      session: makeSession(id),
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: null,
      config: { ui: { show_agent_activity: true } },
      messages: [makeRichMessage(0, { id: `${id}-m0`, session_id: id })],
      next_before_id: null,
      turn_state: idleTurnState,
      queued: [],
      draft: { text: '' },
    });

    const openStaleGroup: TurnActivityGroupWire = {
      id: 'grp-open-stale',
      open: true,
      status: 'running',
      steps: 1,
      duration_ms: 120,
      anchor_message_id: 'session-b-m0',
      anchor_position: 'before',
      started_at: '2026-12-11T00:00:00Z',
    };
    const closedFreshGroup: TurnActivityGroupWire = {
      id: 'grp-closed-fresh',
      open: false,
      status: 'done',
      steps: 3,
      duration_ms: 480,
      anchor_message_id: 'session-b-m0',
      anchor_position: 'before',
      started_at: '2026-12-11T00:00:00Z',
      ended_at: '2026-12-11T00:00:01Z',
    };

    const activityA = deferred<{ groups: TurnActivityGroupWire[] }>();
    let bActivityCalls = 0;
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      id === 'session-a' ? Promise.resolve(makeBootstrap('session-a')) : bootstrapB.promise,
    );
    mocks.api.getSessionActivity.mockImplementation((id: string) => {
      if (id === 'session-a') return activityA.promise;
      bActivityCalls += 1;
      // Call 1 = parallel prefetch issued while turn was still finishing (open: true);
      // Call 2+ = fresh authoritative summary after turn settled (open: false).
      return Promise.resolve({ groups: bActivityCalls === 1 ? [openStaleGroup] : [closedFreshGroup] });
    });

    render(
      <MemoryRouter initialEntries={['/chat/session-a']}>
        <Routes>
          <Route
            path="/chat/:sessionId"
            element={
              <>
                <SwitchButton />
                <ChatPage />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    // Wait for session-a's initial activity call to be in flight, then switch to session-b
    // while session-a's refresh is still in flight so session-b's bootstrap queues its prefetch!
    await waitFor(() => expect(mocks.api.getSessionActivity).toHaveBeenCalledWith('session-a'));
    fireEvent.click(screen.getByRole('button', { name: 'switch to b' }));
    await waitFor(() => expect(bActivityCalls).toBe(1));

    // Resolve bootstrapB with foreground='idle' while activityA is still in flight:
    // scheduleActivityRefresh queues session-b's prefetch in activityRefreshPendingPrefetchRef.
    await act(async () => {
      bootstrapB.resolve(makeBootstrap('session-b'));
    });

    // Now a trailing non-prefetched SSE turn.end arrives BEFORE activityA resolves:
    // it MUST overwrite/clear the queued prefetch slot with null so the trailing refresh
    // performs a fresh getSessionActivity('session-b') instead of reusing call 1!
    act(() => {
      eventHandlers?.onTurnEnd?.({ session_id: 'session-b' });
    });

    // Let activityA settle so the trailing refresh runs.
    await act(async () => {
      activityA.resolve({ groups: [] });
    });
    await waitFor(() => expect(bActivityCalls).toBe(2));
    expect(screen.queryByText('chat.agentActivity.interrupted')).toBeNull();
  });

  it('discards a reused parallel prefetch that returned open:true once bootstrap settled idle and refetches fresh activity', async () => {
    const SwitchButton = () => {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/chat/session-b')}>
          switch to b
        </button>
      );
    };

    const bootstrapB = deferred<ReturnType<typeof makeBootstrap>>();
    const makeBootstrap = (id: string) => ({
      session: makeSession(id),
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: null,
      config: { ui: { show_agent_activity: true } },
      messages: [makeRichMessage(0, { id: `${id}-m0`, session_id: id })],
      next_before_id: null,
      turn_state: idleTurnState,
      queued: [],
      draft: { text: '' },
    });

    const openStaleGroup: TurnActivityGroupWire = {
      id: 'grp-open-stale',
      open: true,
      status: 'running',
      steps: 1,
      duration_ms: 120,
      anchor_message_id: 'session-b-m0',
      anchor_position: 'before',
      started_at: '2026-12-11T00:00:00Z',
    };
    const closedFreshGroup: TurnActivityGroupWire = {
      id: 'grp-closed-fresh',
      open: false,
      status: 'done',
      steps: 3,
      duration_ms: 480,
      anchor_message_id: 'session-b-m0',
      anchor_position: 'before',
      started_at: '2026-12-11T00:00:00Z',
      ended_at: '2026-12-11T00:00:01Z',
    };

    let bActivityCalls = 0;
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      id === 'session-a' ? Promise.resolve(makeBootstrap('session-a')) : bootstrapB.promise,
    );
    mocks.api.getSessionActivity.mockImplementation((id: string) => {
      if (id === 'session-a') return Promise.resolve({ groups: [] });
      bActivityCalls += 1;
      // Call 1 = early parallel prefetch (returned open:true while turn was ending);
      // Call 2 = fallback fresh fetch triggered because foreground settled to 'idle'.
      return Promise.resolve({ groups: bActivityCalls === 1 ? [openStaleGroup] : [closedFreshGroup] });
    });

    render(
      <MemoryRouter initialEntries={['/chat/session-a']}>
        <Routes>
          <Route
            path="/chat/:sessionId"
            element={
              <>
                <SwitchButton />
                <ChatPage />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.api.getSessionActivity).toHaveBeenCalledWith('session-a'));
    fireEvent.click(screen.getByRole('button', { name: 'switch to b' }));
    await waitFor(() => expect(bActivityCalls).toBe(1));

    // Bootstrap settles foreground='idle' with NO SSE turn.end in between.
    // refreshActivity sees open:true in the early prefetch while foreground==='idle',
    // discards it, and fetches fresh (call 2) so no orange interrupted chip ever renders.
    await act(async () => {
      bootstrapB.resolve(makeBootstrap('session-b'));
    });

    await waitFor(() => expect(bActivityCalls).toBe(2));
    expect(screen.queryByText('chat.agentActivity.interrupted')).toBeNull();
  });

  it('starts server older-page fetch in parallel with local IndexedDB older read', async () => {
    const localOlder = deferred<{
      messages: WorkbenchMessage[];
      startReached: boolean;
      moreStored: boolean;
    } | null>();
    const serverOlder = deferred<{ messages: WorkbenchMessage[]; next_before_id: string | null }>();

    vi.spyOn(localStore, 'readLocalStoreOlder').mockReturnValue(localOlder.promise);
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session: makeSession('session-page'),
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: null,
      config: { ui: {} },
      messages: [
        makeRichMessage(10, { id: 'm10', session_id: 'session-page' }),
        makeRichMessage(11, { id: 'm11', session_id: 'session-page' }),
      ],
      next_before_id: 'm10',
      turn_state: idleTurnState,
      queued: [],
      draft: { text: '' },
    });
    mocks.api.listSessionMessages.mockReturnValue(serverOlder.promise);

    const { container } = render(
      <MemoryRouter initialEntries={['/chat/session-page']}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText(/User turn 10/)).toBeTruthy());

    const scroller = container.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 2000 });
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 600 });
    Object.defineProperty(scroller, 'scrollTop', { configurable: true, writable: true, value: 10 });

    fireEvent.wheel(scroller, { deltaY: -120 });

    // Even while local IndexedDB older read is still pending, server listSessionMessages already started!
    await waitFor(() => {
      expect(localStore.readLocalStoreOlder).toHaveBeenCalledTimes(1);
      expect(mocks.api.listSessionMessages).toHaveBeenCalledWith('session-page', expect.objectContaining({
        limit: 50,
        beforeId: 'm10',
      }));
    });

    await act(async () => {
      localOlder.resolve(null);
      serverOlder.resolve({
        messages: [makeRichMessage(9, { id: 'm9', session_id: 'session-page' })],
        next_before_id: null,
      });
    });
  });
});
