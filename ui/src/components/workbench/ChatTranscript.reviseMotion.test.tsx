/** @vitest-environment jsdom */
import { createRef, type ComponentProps } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import {
  REWRITE_BUTTON_HOLD_FALLBACK_MS,
  REWRITE_GHOST_ATTRIBUTE,
  REWRITE_WASH_ATTRIBUTE,
} from '../../lib/transcriptMotion';

vi.mock('../../context/ApiContext', () => ({
  useApi: () => ({
    getVaultProvisionRequest: vi.fn().mockResolvedValue({ request: null }),
    getVaultProvisionRequestById: vi.fn().mockResolvedValue({ request: null }),
  }),
}));
vi.mock('../ui/vault-secret-dialog-lazy', () => {
  const MockDialog = ({ open }: { open: boolean }) =>
    open ? (
      <span data-testid="mock-secret-dialog">
        <input data-testid="secret-draft-input" defaultValue="" />
      </span>
    ) : null;
  return {
    LazyVaultSecretDialog: Object.assign(MockDialog, {
      preload: () => Promise.resolve(),
      reset: () => undefined,
    }),
  };
});
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({ botForSession: () => undefined, displayName: () => '' }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => false,
  useIsDesktop: () => false,
}));

import { Transcript } from './ChatTranscript';
import { MessageRow } from './ChatMessageRow';
import { Markdown } from '../ui/markdown';
import type { CitationBinding } from '../../lib/citations';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh',
  fallbackLng: 'zh',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

type MockAnimRecord = {
  target: Element;
  keyframes: Keyframe[];
  options: KeyframeAnimationOptions;
  id: string;
  playState: AnimationPlayState;
  currentTime: number;
  cancel: () => void;
  finish: () => void;
  finished: Promise<Animation>;
};

function installMockWaapi() {
  const records: MockAnimRecord[] = [];
  const origAnimate = Element.prototype.animate;
  const origGetAnimations = Element.prototype.getAnimations;

  const byElement = new WeakMap<Element, MockAnimRecord[]>();

  Element.prototype.animate = function mockAnimate(
    keyframes: Keyframe[] | PropertyIndexedKeyframes | null,
    options?: number | KeyframeAnimationOptions,
  ) {
    let resolveFinished!: (a: Animation) => void;
    let rejectFinished!: (err: unknown) => void;
    const finished = new Promise<Animation>((res, rej) => {
      resolveFinished = res;
      rejectFinished = rej;
    });
    // Prevent unhandled rejection noise when tests intentionally cancel.
    void finished.catch(() => undefined);

    const normalizedOpts: KeyframeAnimationOptions =
      typeof options === 'number' ? { duration: options } : { ...(options ?? {}) };
    const record: MockAnimRecord = {
      target: this,
      keyframes: Array.isArray(keyframes) ? keyframes : [],
      options: normalizedOpts,
      id: '',
      playState: 'running',
      currentTime: 0,
      finished,
      cancel() {
        if (record.playState === 'idle') return;
        record.playState = 'idle';
        rejectFinished(new DOMException('Animation cancelled', 'AbortError'));
      },
      finish() {
        if (record.playState === 'finished') return;
        record.playState = 'finished';
        resolveFinished(record as unknown as Animation);
      },
    };
    records.push(record);
    const list = byElement.get(this) ?? [];
    list.push(record);
    byElement.set(this, list);
    return record as unknown as Animation;
  };

  Element.prototype.getAnimations = function mockGetAnimations() {
    return (byElement.get(this) ?? []).filter(
      (r) => r.playState === 'running',
    ) as unknown as Animation[];
  };

  return {
    records,
    restore() {
      Element.prototype.animate = origAnimate;
      Element.prototype.getAnimations = origGetAnimations;
    },
  };
}

function makeMessage(id: string, over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id,
    scope_id: 'scope_1',
    session_id: 'ses_motion',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: 'pm',
    native_message_id: null,
    parent_native_message_id: null,
    text: `Body of ${id}`,
    content: {},
    metadata: {},
    created_at: '2026-12-23T04:00:00Z',
    updated_at: '2026-12-23T04:00:00Z',
    delivered_at: null,
    read_at: '2026-12-23T04:00:00Z',
    revision: 1,
    revised_at: null,
    seen_revision: 1,
    ...over,
  };
}

type TranscriptProps = ComponentProps<typeof Transcript>;

function mountTranscript(
  initialMessages: WorkbenchMessage[],
  options: {
    reviseLatest?: boolean;
    pinned?: boolean;
    surfaceVisible?: boolean;
    onQuickReply?: TranscriptProps['onQuickReply'];
    working?: boolean;
  } = {},
) {
  const followingTailRef = createRef<boolean>() as React.MutableRefObject<boolean>;
  followingTailRef.current = options.pinned ?? true;
  const pendingLiveRevs = new Map<string, number>();
  const isLiveRevision = (id: string, rev: number) => pendingLiveRevs.get(id) === rev;
  const getPendingLiveRevisions = () => pendingLiveRevs;
  const onQuickReply = options.onQuickReply ?? vi.fn(() => true);
  const session = normalizeSessionInfo({
    remote: false,
    revise_latest: options.reviseLatest ?? true,
  });

  const props: TranscriptProps = {
    messages: initialMessages,
    session: {
      id: 'ses_motion',
      scope_id: 'scope_1',
      project_id: null,
      title: '小舟',
      agent_id: null,
      agent_name: 'codex',
      agent_backend: 'codex',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      pinned: false,
      agent_status: 'idle',
      workdir: null,
      native_session_id: null,
      created_at: '2026-12-23T04:00:00Z',
      updated_at: '2026-12-23T04:00:00Z',
      last_active_at: '2026-12-23T04:00:00Z',
      metadata: {},
    } as WorkbenchSession,
    agentDisplayName: '小舟',
    working: options.working ?? false,
    hasOlder: false,
    loadingOlder: false,
    historyGap: false,
    onLoadOlder: vi.fn().mockResolvedValue(true),
    needsLatestReload: false,
    onReloadLatest: vi.fn().mockResolvedValue(true),
    jumpTarget: null,
    onJumpHandled: vi.fn(),
    highlightedId: null,
    messageFontSize: 13,
    onQuickReply,
    onFailureRetry: vi.fn(),
    provisionRequestsByMessage: new Map(),
    onVaultRequestResolved: vi.fn(),
    onQuoteSelection: vi.fn(),
    onAskInNewSession: vi.fn(),
    readOnly: false,
    followingTailRef,
    unreadHydrated: true,
    surfaceVisible: options.surfaceVisible ?? true,
    isLiveRevision,
    getPendingLiveRevisions,
  };

  const wrap = (p: TranscriptProps) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={session}>
            <Transcript {...p} />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );

  const makeRect = (left: number, top: number, width: number, height: number): DOMRect => ({
    left,
    top,
    right: left + width,
    bottom: top + height,
    width,
    height,
    x: left,
    y: top,
    toJSON: () => ({}),
  });
  const seedOnScreenGeometry = (container: HTMLElement) => {
    const scroller = container.querySelector<HTMLElement>('[data-testid="chat-transcript"]');
    if (scroller) scroller.getBoundingClientRect = () => makeRect(0, 0, 390, 700);
    container.querySelectorAll<HTMLElement>('[data-message-id]').forEach((row, index) => {
      row.getBoundingClientRect = () => makeRect(0, 100 + index * 120, 350, 100);
    });
  };

  const view = render(wrap(props));
  seedOnScreenGeometry(view.container);
  if (options.pinned === false) {
    followingTailRef.current = false;
  }

  return {
    ...view,
    onQuickReply,
    followingTailRef,
    applyLiveRewrite(nextMessages: WorkbenchMessage[], liveId: string, nextRev: number) {
      pendingLiveRevs.set(liveId, nextRev);
      props.messages = nextMessages;
      act(() => {
        view.rerender(wrap({ ...props }));
      });
      pendingLiveRevs.clear();
    },
    applyReadUpdate(nextMessages: WorkbenchMessage[]) {
      pendingLiveRevs.clear();
      props.messages = nextMessages;
      act(() => {
        view.rerender(wrap({ ...props }));
      });
    },
    rerenderProps(patch: Partial<TranscriptProps>) {
      Object.assign(props, patch);
      view.rerender(wrap({ ...props }));
    },
  };
}

function setReducedMotion(matches: boolean) {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn((query: string) => ({
      matches: query.includes('prefers-reduced-motion') ? matches : false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
}

describe('ChatTranscript revise-latest swap motion & button safety hold (Commit A)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    setReducedMotion(false);
    vi.stubGlobal('CSS', { escape: (s: string) => s });
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('(5) holds buttons against pointer click AND Enter key even when button words stay identical, then unlocks after hold', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ delay: null });
    const v1 = makeMessage('m1', {
      text: '上线改到周三了。\n\n帮助文档用浅色还是深色？',
      revision: 1,
      content: { quick_replies: ['用浅色', '用深色'] },
    });
    const view = mountTranscript([v1]);

    // Focus button BEFORE the rewrite lands (simulating keyboard user ready to press Enter).
    const btnBefore = screen.getByRole('button', { name: '用浅色' }) as HTMLButtonElement;
    btnBefore.focus();
    expect(document.activeElement).toBe(btnBefore);

    // Live rewrite changes text above while keeping the EXACT SAME button words.
    const v2 = makeMessage('m1', {
      text: '上线改到周三了。\n\n复验约在周二上午十点。帮助文档用浅色还是深色？',
      revision: 2,
      revised_at: '2026-12-23T04:05:00Z',
      content: { quick_replies: ['用浅色', '用深色'] },
    });
    view.applyLiveRewrite([v2], 'm1', 2);

    // From frame 0: buttons are held (place kept, hidden, inert, disabled).
    const qr = view.container.querySelector('[data-quick-replies]') as HTMLElement;
    expect(qr).not.toBeNull();
    expect(qr.hasAttribute('data-quick-replies-held')).toBe(true);
    expect(qr.className).toContain('opacity-0');
    const btnDuring = view.container.querySelector('[data-quick-replies] button') as HTMLButtonElement;
    expect(btnDuring.disabled).toBe(true);

    // Pressing by pointer AND by Enter during the hold does nothing.
    fireEvent.click(btnDuring);
    await user.keyboard('{Enter}');
    expect(view.onQuickReply).not.toHaveBeenCalled();

    // Still held well into the hold window.
    act(() => {
      vi.advanceTimersByTime(300);
    });
    expect(qr.hasAttribute('data-quick-replies-held')).toBe(true);
    fireEvent.click(btnDuring);
    expect(view.onQuickReply).not.toHaveBeenCalled();

    // Past expiry: hold ends, buttons become interactive and Enter sends revision 2.
    act(() => {
      vi.advanceTimersByTime(REWRITE_BUTTON_HOLD_FALLBACK_MS - 250);
    });
    expect(qr.hasAttribute('data-quick-replies-held')).toBe(false);
    expect(btnDuring.disabled).toBe(false);
    btnDuring.focus();
    await user.keyboard('{Enter}');
    expect(view.onQuickReply).toHaveBeenCalledExactlyOnceWith('m1', '用浅色', 2);
  });

  it('(6) hold ends only by timer, hidden page/surface, or unmount/offload; animation cancel or dots leaving at 100 ms does NOT shorten it', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '第一段不变。\n\n旧的第二段。',
        revision: 1,
        content: { quick_replies: ['A', 'B'] },
      });
      const v2 = makeMessage('m1', {
        text: '第一段不变。\n\n新的第二段。',
        revision: 2,
        revised_at: '2026-12-23T04:05:00Z',
        content: { quick_replies: ['C', 'D'] },
      });

      // 6a. Rewrite while working dots are present; 100 ms later the dots leave (cancelling/replacing
      // the running glide): buttons MUST still be dead at 400 ms, alive after 530 ms, and wash stays intact.
      const viewDots = mountTranscript([v1], { working: true });
      viewDots.applyLiveRewrite([v2], 'm1', 2);
      expect(viewDots.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      expect(viewDots.container.querySelectorAll(`[${REWRITE_WASH_ATTRIBUTE}]`)).toHaveLength(1);
      act(() => {
        vi.advanceTimersByTime(100);
      });
      // Turn ends -> working dots depart (triggers a new glide, cancelling any earlier glide).
      act(() => {
        viewDots.rerenderProps({ working: false });
      });
      // Also explicitly cancel any running animations on the transcript: hold must STILL ride its timer.
      act(() => {
        for (const anim of [...waapi.records]) anim.cancel();
      });
      act(() => {
        vi.advanceTimersByTime(300); // t = 400 ms total (< 530 ms)
      });
      expect(viewDots.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      expect(
        (viewDots.container.querySelector('[data-quick-replies] button') as HTMLButtonElement)
          .disabled,
      ).toBe(true);
      act(() => {
        vi.advanceTimersByTime(140); // t = 540 ms total (> 530 ms)
      });
      expect(viewDots.container.querySelector('[data-quick-replies-held]')).toBeNull();
      expect(
        (viewDots.container.querySelector('[data-quick-replies] button') as HTMLButtonElement)
          .disabled,
      ).toBe(false);
      viewDots.unmount();

      // 6b. Page hidden in between -> hold ends immediately.
      const viewHide = mountTranscript([v1]);
      viewHide.applyLiveRewrite([v2], 'm1', 2);
      expect(viewHide.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      act(() => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(viewHide.container.querySelector('[data-quick-replies-held]')).toBeNull();
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      viewHide.unmount();

      // 6c. Page hidden WHEN the words land -> holds nothing from frame 0.
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      const viewHiddenAtLand = mountTranscript([v1]);
      viewHiddenAtLand.applyLiveRewrite([v2], 'm1', 2);
      expect(viewHiddenAtLand.container.querySelector('[data-quick-replies-held]')).toBeNull();
      expect(
        (viewHiddenAtLand.container.querySelector('[data-quick-replies] button') as HTMLButtonElement)
          .disabled,
      ).toBe(false);
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      viewHiddenAtLand.unmount();

      // 6d. Row unmounted while held -> cleanup releases hold without throwing; remounting is interactive.
      const viewUnmount = mountTranscript([v1]);
      viewUnmount.applyLiveRewrite([v2], 'm1', 2);
      expect(viewUnmount.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      viewUnmount.applyReadUpdate([]);
      viewUnmount.applyReadUpdate([v2]);
      expect(viewUnmount.container.querySelector('[data-quick-replies-held]')).toBeNull();
      viewUnmount.unmount();

      // 6d2. Surface hidden in between (e.g. Show Page covers Chat) -> hold ends immediately, and
      // returning to the surface does NOT re-hold.
      const viewSurface = mountTranscript([v1]);
      viewSurface.applyLiveRewrite([v2], 'm1', 2);
      expect(viewSurface.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      act(() => {
        viewSurface.rerenderProps({ surfaceVisible: false });
      });
      expect(viewSurface.container.querySelector('[data-quick-replies-held]')).toBeNull();
      act(() => {
        viewSurface.rerenderProps({ surfaceVisible: true });
      });
      expect(viewSurface.container.querySelector('[data-quick-replies-held]')).toBeNull();
      viewSurface.unmount();

      // 6e. Reduced motion -> words at once, pale wash present, no fade/glide, buttons back after same hold.
      waapi.records.length = 0;
      setReducedMotion(true);
      const viewReduced = mountTranscript([v1]);
      viewReduced.applyLiveRewrite([v2], 'm1', 2);
      expect(viewReduced.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(viewReduced.container.querySelectorAll(`[${REWRITE_WASH_ATTRIBUTE}]`)).toHaveLength(1);
      expect(viewReduced.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      // Only the 3 s wash animated; no transform glide or word opacity fade-in.
      expect(waapi.records.every((r) => r.target.hasAttribute(REWRITE_WASH_ATTRIBUTE))).toBe(true);
      act(() => {
        vi.advanceTimersByTime(REWRITE_BUTTON_HOLD_FALLBACK_MS);
      });
      expect(viewReduced.container.querySelector('[data-quick-replies-held]')).toBeNull();
      viewReduced.unmount();
    } finally {
      waapi.restore();
    }
  });

  it('(7) second rewrite during the swap: newest words win, at most one ghost copy, and hold restarts', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '第一版文案。',
        revision: 1,
        content: { quick_replies: ['选项一'] },
      });
      const v2 = makeMessage('m1', {
        text: '第二版文案。',
        revision: 2,
        revised_at: '2026-12-23T04:05:00Z',
        content: { quick_replies: ['选项二'] },
      });
      const v3 = makeMessage('m1', {
        text: '第三版最终文案。',
        revision: 3,
        revised_at: '2026-12-23T04:05:01Z',
        content: { quick_replies: ['选项三'] },
      });
      const view = mountTranscript([v1]);

      view.applyLiveRewrite([v2], 'm1', 2);
      expect(view.container.querySelectorAll(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toHaveLength(1);

      // Advance 300 ms into hold 1, then land rev 3.
      act(() => {
        vi.advanceTimersByTime(300);
      });
      view.applyLiveRewrite([v3], 'm1', 3);

      // Newest words win, at most one ghost copy exists, and hold restarted cleanly.
      expect(view.container.textContent).toContain('第三版最终文案。');
      expect(view.container.querySelectorAll(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toHaveLength(1);
      expect(view.container.querySelector('[data-quick-replies-held]')).not.toBeNull();

      // Past original 530 ms mark (300 + 250 = 550 ms), second hold is STILL active!
      act(() => {
        vi.advanceTimersByTime(250);
      });
      expect(view.container.querySelector('[data-quick-replies-held]')).not.toBeNull();

      // After full second hold (250 + 280 = 530 ms), buttons unlock.
      act(() => {
        vi.advanceTimersByTime(280);
      });
      expect(view.container.querySelector('[data-quick-replies-held]')).toBeNull();
    } finally {
      waapi.restore();
    }
  });

  it('(9) scrolled up: nothing moves, nothing fades, no wash; holds buttons without reveal fade', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '旧内容。',
        revision: 1,
        content: { quick_replies: ['确认'] },
      });
      const v2 = makeMessage('m1', {
        text: '新内容。',
        revision: 2,
        revised_at: '2026-12-23T04:05:00Z',
        content: { quick_replies: ['确认'] },
      });

      // Scrolled up (`pinned: false`), row visible on screen -> no motion, no wash, YES button hold (no fade on reveal).
      const viewOn = mountTranscript([v1], { pinned: false });
      const scrollerOn = viewOn.container.querySelector('[data-testid="chat-transcript"]') as HTMLElement;
      const rowOn = viewOn.container.querySelector('[data-message-id="m1"]') as HTMLElement;
      scrollerOn.getBoundingClientRect = () => new DOMRect(0, 0, 390, 700);
      rowOn.getBoundingClientRect = () => new DOMRect(0, 100, 350, 120);

      viewOn.applyLiveRewrite([v2], 'm1', 2);
      expect(viewOn.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(viewOn.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      expect(waapi.records).toHaveLength(0);
      expect(viewOn.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
      act(() => {
        vi.advanceTimersByTime(REWRITE_BUTTON_HOLD_FALLBACK_MS);
      });
      expect(viewOn.container.querySelector('[data-quick-replies-held]')).toBeNull();
      // Scrolled up: buttons reappear at once with zero fade-in animation.
      expect(waapi.records).toHaveLength(0);
      viewOn.unmount();

      // Scrolled up far above (`pinned: false`), row OFF screen -> no motion, no wash, no ghost.
      const viewOff = mountTranscript([v1], { pinned: false });
      const scrollerOff = viewOff.container.querySelector('[data-testid="chat-transcript"]') as HTMLElement;
      const rowOff = viewOff.container.querySelector('[data-message-id="m1"]') as HTMLElement;
      scrollerOff.getBoundingClientRect = () => new DOMRect(0, 0, 390, 700);
      rowOff.getBoundingClientRect = () => new DOMRect(0, 900, 350, 120);

      viewOff.applyLiveRewrite([v2], 'm1', 2);
      expect(viewOff.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(viewOff.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      expect(waapi.records).toHaveLength(0);
      viewOff.unmount();
    } finally {
      waapi.restore();
    }
  });

  it('(12) switch off runs nothing of A (no hold, no wash, no ghost, no stable-block tags)', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '第一段。\n\n旧第二段。',
        revision: 1,
        content: { quick_replies: ['选项'] },
      });
      const v2 = makeMessage('m1', {
        text: '第一段。\n\n新第二段。',
        revision: 2,
        revised_at: '2026-12-23T04:05:00Z',
        content: { quick_replies: ['选项'] },
      });
      const view = mountTranscript([v1], { reviseLatest: false });
      expect(view.container.querySelector('[data-message-revision]')).toBeNull();
      expect(view.container.querySelector('[data-rev-block-key]')).toBeNull();

      view.applyLiveRewrite([v2], 'm1', 2);
      expect(view.container.querySelector('[data-quick-replies-held]')).toBeNull();
      expect(view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(view.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      expect(waapi.records).toHaveLength(0);
    } finally {
      waapi.restore();
    }
  });

  it('does not swap on a read update (reconcile/bootstrap) and never holds on an equal-revision metadata update', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '第一版。',
        revision: 1,
        content: { quick_replies: ['A', 'B'] },
      });
      const view = mountTranscript([v1]);

      // 1. Read update raising revision (not live) -> no swap, no ghost, no wash, no glide
      // (self-holding QuickReplies still protects visible buttons on a mounted row until timer expires).
      const v2FromRead = makeMessage('m1', {
        text: '读取来的第二版。',
        revision: 2,
        revised_at: '2026-12-23T04:05:00Z',
        content: { quick_replies: ['A', 'B'] },
      });
      view.applyReadUpdate([v2FromRead]);
      expect(view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(view.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      expect(waapi.records).toHaveLength(0);
      act(() => {
        vi.advanceTimersByTime(REWRITE_BUTTON_HOLD_FALLBACK_MS);
      });
      expect(view.container.querySelector('[data-quick-replies-held]')).toBeNull();

      // 2. Equal-revision update (e.g. seen_revision / read_at change) -> no swap and NO hold.
      waapi.records.length = 0;
      view.applyLiveRewrite([{ ...v2FromRead, seen_revision: 2 }], 'm1', 2);
      expect(view.container.querySelector('[data-quick-replies-held]')).toBeNull();
      expect(waapi.records).toHaveLength(0);
    } finally {
      waapi.restore();
    }
  });

  it('(3) unchanged START and END paragraphs keep their exact DOM nodes when middle grows, and wash marks only changed paragraphs', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '开头段落保持不变。\n\n中间旧段落。\n\n末尾段落请填写 $<OPENAI_KEY> 后继续。',
        revision: 1,
      });
      const view = mountTranscript([v1]);

      const md = view.container.querySelector('[data-message-id="m1"] .vr-markdown') as HTMLElement;
      expect(md.children).toHaveLength(3);
      const startNodeBefore = md.children[0];
      const endNodeBefore = md.children[2];
      const secretBtnBefore = endNodeBefore.querySelector('button');
      expect(secretBtnBefore).not.toBeNull();

      // Live rewrite expands middle from 1 paragraph to 2 paragraphs while keeping start and end identical.
      const v2 = makeMessage('m1', {
        text: '开头段落保持不变。\n\n中间新段落一。\n\n中间新段落二。\n\n末尾段落请填写 $<OPENAI_KEY> 后继续。',
        revision: 2,
        revised_at: '2026-12-23T04:05:00Z',
      });
      view.applyLiveRewrite([v2], 'm1', 2);

      expect(md.children).toHaveLength(4);
      // Unchanged START and END paragraphs keep their EXACT DOM nodes (never remounted!).
      expect(md.children[0]).toBe(startNodeBefore);
      expect(md.children[3]).toBe(endNodeBefore);
      expect(md.children[3].querySelector('button')).toBe(secretBtnBefore);

      // Pale mint wash is ONLY on the two changed middle paragraphs, never on start or end.
      expect(md.children[0].querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      expect(md.children[1].querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).not.toBeNull();
      expect(md.children[2].querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).not.toBeNull();
      expect(md.children[3].querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
    } finally {
      waapi.restore();
    }
  });

  it('(10) live withdrawal fades bubble and buttons together and leaves head; reduced motion swaps at once', () => {
    const waapi = installMockWaapi();
    try {
      const v1 = makeMessage('m1', {
        text: '将被撤回的消息。',
        revision: 1,
        content: { quick_replies: ['选项 A'] },
      });
      const withdrawn = makeMessage('m1', {
        text: '',
        revision: 2,
        revised_at: '2026-12-23T04:10:00Z',
        withdrawn: true,
        content: {},
      });

      // Normal motion: inert ghost fades out bubble + buttons together; head stays.
      const view = mountTranscript([v1]);
      view.applyLiveRewrite([withdrawn], 'm1', 2);
      const ghost = view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}="m1"]`) as HTMLElement;
      expect(ghost).not.toBeNull();
      expect(ghost.getAttribute('aria-hidden')).toBe('true');
      expect(ghost.inert).toBe(true);
      expect(ghost.textContent).toContain('将被撤回的消息。');
      expect(ghost.textContent).toContain('选项 A');
      expect(view.container.querySelector('[data-message-id="m1"] [data-message-withdrawn]')).not.toBeNull();
      expect(view.container.querySelector('[data-message-id="m1"] [data-message-bubble]')).toBeNull();
      view.unmount();

      // Reduced motion: withdraws at once with no ghost and no animation.
      waapi.records.length = 0;
      setReducedMotion(true);
      const viewReduced = mountTranscript([v1]);
      viewReduced.applyLiveRewrite([withdrawn], 'm1', 2);
      expect(viewReduced.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(waapi.records).toHaveLength(0);
      expect(viewReduced.container.querySelector('[data-message-id="m1"] [data-message-withdrawn]')).not.toBeNull();
    } finally {
      waapi.restore();
    }
  });

  it('(6) row offload unmounts an active button hold cleanly, and buttons newly appearing on a rewrite (0 -> N) start held', () => {
    const onQuickReply = vi.fn(() => true);
    const v1 = makeMessage('m1', {
      text: '第一版没有按钮。',
      revision: 1,
      content: {},
    });
    const v2 = makeMessage('m1', {
      text: '第二版新增按钮。',
      revision: 2,
      revised_at: '2026-12-23T04:05:00Z',
      content: { quick_replies: ['确定'] },
    });
    const session = normalizeSessionInfo({ remote: false, revise_latest: true });
    const renderRow = (message: WorkbenchMessage, offloadedHeight: number | null) => (
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <MemoryRouter>
            <InstanceAuthorizationProvider session={session}>
              <MessageRow
                message={message}
                agentDisplayName="小舟"
                highlighted={false}
                messageFontSize={13}
                onQuickReply={onQuickReply}
                provisionRequests={[]}
                onVaultRequestResolved={vi.fn()}
                offloadedHeight={offloadedHeight}
              />
            </InstanceAuthorizationProvider>
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>
    );

    const view = render(renderRow(v1, null));
    expect(view.container.querySelector('[data-quick-replies]')).toBeNull();

    // 0 -> N buttons on revision raise: buttons mount ALREADY held from frame 0.
    view.rerender(renderRow(v2, null));
    expect(view.container.querySelector('[data-quick-replies-held]')).not.toBeNull();
    fireEvent.click(view.container.querySelector('[data-quick-replies] button') as HTMLButtonElement);
    expect(onQuickReply).not.toHaveBeenCalled();

    // Offloading the row while held unmounts QuickReplies; restoring renders it interactive.
    view.rerender(renderRow(v2, 120));
    expect(view.container.querySelector('[data-offloaded-body]')).not.toBeNull();
    view.rerender(renderRow(v2, null));
    expect(view.container.querySelector('[data-quick-replies-held]')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '确定' }));
    expect(onQuickReply).toHaveBeenCalledExactlyOnceWith('m1', '确定', 2);
  });

  it('(find) find-in-chat highlighting keeps stable block DOM nodes and preserves a filled SecretRequestCard', () => {
    const msg = makeMessage('m1', {
      text: '第一段包含关键词命中。\n\n请填写关键词对应的密钥 $<OPENAI_KEY> 后继续。',
      revision: 1,
    });
    const view = mountTranscript([msg]);
    const md = view.container.querySelector('[data-message-id="m1"] .vr-markdown') as HTMLElement;
    const p0Before = md.children[0];
    const p1Before = md.children[1];
    const secretBtnBefore = p1Before.querySelector('button') as HTMLButtonElement;
    expect(secretBtnBefore).not.toBeNull();

    // Open the SecretRequestCard and type a draft secret value into its input.
    fireEvent.click(secretBtnBefore);
    const inputBefore = screen.getByTestId('secret-draft-input') as HTMLInputElement;
    fireEvent.change(inputBefore, { target: { value: 'sk-synthetic-draft-123' } });
    expect(inputBefore.value).toBe('sk-synthetic-draft-123');

    // Toggle find-in-chat query that inserts <mark> highlights into BOTH paragraphs.
    act(() => {
      view.rerenderProps({
        find: {
          query: '关键词',
          activeMatch: { messageId: 'm1', occurrenceInMessage: 0 },
          matchedMessageIds: new Set(['m1']),
        },
      });
    });

    expect(md.querySelectorAll('mark').length).toBeGreaterThanOrEqual(2);
    // Exact same DOM nodes, open dialog, and typed secret value (never remounted!).
    expect(md.children[0]).toBe(p0Before);
    expect(md.children[1]).toBe(p1Before);
    expect(md.children[1].querySelector('button')).toBe(secretBtnBefore);
    const inputAfterFind = screen.getByTestId('secret-draft-input') as HTMLInputElement;
    expect(inputAfterFind).toBe(inputBefore);
    expect(inputAfterFind.value).toBe('sk-synthetic-draft-123');

    // Clearing find query also keeps exact DOM nodes and typed value.
    act(() => {
      view.rerenderProps({ find: undefined });
    });
    expect(md.children[0]).toBe(p0Before);
    expect(md.children[1]).toBe(p1Before);
    expect((screen.getByTestId('secret-draft-input') as HTMLInputElement).value).toBe('sk-synthetic-draft-123');
  });

  it('(P2-1) Find open + live rewrite of FIRST paragraph preserves filled SecretRequestCard in unchanged END paragraph', () => {
    const v1 = makeMessage('m1', {
      text: '第一段旧文案。\n\n请填写关键词对应的密钥 $<OPENAI_KEY> 后继续。',
      revision: 1,
    });
    const view = mountTranscript([v1]);
    const md = view.container.querySelector('[data-message-id="m1"] .vr-markdown') as HTMLElement;
    const endBefore = md.children[1];
    const secretBtn = endBefore.querySelector('button') as HTMLButtonElement;
    fireEvent.click(secretBtn);
    const inputBefore = screen.getByTestId('secret-draft-input') as HTMLInputElement;
    fireEvent.change(inputBefore, { target: { value: 'sk-keep-across-find-rewrite' } });

    // Open Find matching text inside the unchanged end paragraph.
    act(() => {
      view.rerenderProps({
        find: {
          query: '关键词',
          activeMatch: { messageId: 'm1', occurrenceInMessage: 0 },
          matchedMessageIds: new Set(['m1']),
        },
      });
    });
    expect(md.children[1].querySelectorAll('mark').length).toBeGreaterThanOrEqual(1);

    // Now live-rewrite the FIRST paragraph while Find is STILL open!
    const v2 = makeMessage('m1', {
      text: '第一段全新文案。\n\n中间新增段落。\n\n请填写关键词对应的密钥 $<OPENAI_KEY> 后继续。',
      revision: 2,
      revised_at: '2026-12-23T05:00:00Z',
    });
    view.applyLiveRewrite([v2], 'm1', 2);

    expect(md.children).toHaveLength(3);
    // Unchanged END paragraph MUST keep exact DOM node, open dialog, and typed secret value!
    expect(md.children[2]).toBe(endBefore);
    const inputAfter = screen.getByTestId('secret-draft-input') as HTMLInputElement;
    expect(inputAfter).toBe(inputBefore);
    expect(inputAfter.value).toBe('sk-keep-across-find-rewrite');
  });

  it('(P1) preserves top-level raw HTML blocks (<details> between paragraphs, and a bare <div> message) with switch on', () => {
    const detailsMsg = makeMessage('m_html_1', {
      text: '结论如下。\n\n<details><summary>展开</summary>重要数字 42</details>\n\n完。',
      revision: 1,
    });
    const divOnlyMsg = makeMessage('m_html_2', {
      text: '<div>仅有一段原始标签内容</div>',
      revision: 1,
    });

    const viewOn = mountTranscript([detailsMsg, divOnlyMsg], { reviseLatest: true });
    const row1On = viewOn.container.querySelector('[data-message-id="m_html_1"] .vr-markdown')!;
    const row2On = viewOn.container.querySelector('[data-message-id="m_html_2"] .vr-markdown')!;
    expect(row1On.textContent).toContain('结论如下。');
    expect(row1On.textContent).toContain('重要数字 42');
    expect(row1On.textContent).toContain('完。');
    expect(row2On.textContent).toContain('仅有一段原始标签内容');
    viewOn.unmount();

    const viewOff = mountTranscript([detailsMsg, divOnlyMsg], { reviseLatest: false });
    const row1Off = viewOff.container.querySelector('[data-message-id="m_html_1"] .vr-markdown')!;
    const row2Off = viewOff.container.querySelector('[data-message-id="m_html_2"] .vr-markdown')!;
    expect(row1On.textContent).toBe(row1Off.textContent);
    expect(row2On.textContent).toBe(row2Off.textContent);
    viewOff.unmount();
  });

  it('(P3-1, P3-2, P3-3, cleanup) strips wash spans from second-rewrite ghosts, releases finished swaps, avoids table wash outset, skips hidden/off-screen swaps, and cleans up on surface hide or session change', async () => {
    const waapi = installMockWaapi();
    try {
      // 1. P3-1: second rewrite within 3 s must NOT clone a static wash span (`.bg-mint-soft`) into the ghost.
      const v1 = makeMessage('m1', { text: '版本一。', revision: 1 });
      const v2 = makeMessage('m1', { text: '版本二。', revision: 2, revised_at: '2026-12-23T05:00:00Z' });
      const v3 = makeMessage('m1', { text: '版本三。', revision: 3, revised_at: '2026-12-23T05:00:01Z' });
      const view = mountTranscript([v1]);
      view.applyLiveRewrite([v2], 'm1', 2);
      expect(view.container.querySelectorAll(`[${REWRITE_WASH_ATTRIBUTE}]`)).toHaveLength(1);
      view.applyLiveRewrite([v3], 'm1', 3);
      const ghost = view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}="m1"]`)!;
      expect(ghost).not.toBeNull();
      expect(ghost.querySelector('.bg-mint-soft')).toBeNull();
      expect(ghost.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();

      // 2. Cleanup when surface hides -> removes active ghost & wash immediately.
      act(() => {
        view.rerenderProps({ surfaceVisible: false });
      });
      expect(view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(view.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();

      // 3. Cleanup when session changes WITH non-empty target messages (column stays mounted!) -> removes active ghost & wash.
      act(() => {
        view.rerenderProps({ surfaceVisible: true });
      });
      const v4 = makeMessage('m1', { text: '版本四。', revision: 4, revised_at: '2026-12-23T05:00:02Z' });
      view.applyLiveRewrite([v4], 'm1', 4);
      expect(view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).not.toBeNull();
      const otherMsg = makeMessage('m_other', {
        session_id: 'ses_other',
        text: '另一个会话的消息。',
        revision: 1,
      });
      act(() => {
        view.rerenderProps({
          session: {
            id: 'ses_other',
            scope_id: 'scope_1',
            project_id: null,
            title: '另一会话',
            agent_id: null,
            agent_name: 'codex',
            agent_backend: 'codex',
            agent_variant: null,
            model: null,
            reasoning_effort: null,
            status: 'active',
            pinned: false,
            agent_status: 'idle',
            workdir: null,
            native_session_id: null,
            created_at: '2026-12-23T04:00:00Z',
            updated_at: '2026-12-23T04:00:00Z',
            last_active_at: '2026-12-23T04:00:00Z',
            metadata: {},
          } as WorkbenchSession,
          messages: [otherMsg],
        });
      });
      expect(view.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(view.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      view.unmount();

      // 3b. P3-2: finished swap releases its activeSwaps entry once animations settle (later surface hide does not cancel settled animations).
      waapi.records.length = 0;
      const viewRelease = mountTranscript([v1]);
      viewRelease.applyLiveRewrite([v2], 'm1', 2);
      const swapRecords = [...waapi.records];
      expect(swapRecords.length).toBeGreaterThan(0);
      const cancelSpies = swapRecords.map((rec) => vi.spyOn(rec, 'cancel'));
      act(() => {
        for (const rec of swapRecords) rec.finish();
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      act(() => {
        viewRelease.rerenderProps({ surfaceVisible: false });
      });
      for (const spy of cancelSpies) expect(spy).not.toHaveBeenCalled();
      viewRelease.unmount();

      // 4. Hidden page when rewrite lands -> no swap ghost, no wash.
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      const viewHidden = mountTranscript([v1]);
      viewHidden.applyLiveRewrite([v2], 'm1', 2);
      expect(viewHidden.container.querySelector(`[${REWRITE_GHOST_ATTRIBUTE}]`)).toBeNull();
      expect(viewHidden.container.querySelector(`[${REWRITE_WASH_ATTRIBUTE}]`)).toBeNull();
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      viewHidden.unmount();

      // 5. P3-3: table block wash uses inset-0 (no negative outset causing table scrollbars).
      const tbl1 = makeMessage('m_tbl', { text: '旧表前文案。', revision: 1 });
      const tbl2 = makeMessage('m_tbl', {
        text: '| 列一 | 列二 |\n| --- | --- |\n| 值一 | 值二 |',
        revision: 2,
        revised_at: '2026-12-23T05:00:00Z',
      });
      const viewTbl = mountTranscript([tbl1]);
      viewTbl.applyLiveRewrite([tbl2], 'm_tbl', 2);
      const tblWash = viewTbl.container.querySelector(`.vr-table-scroll [${REWRITE_WASH_ATTRIBUTE}]`) as HTMLElement;
      expect(tblWash).not.toBeNull();
      expect(tblWash.className).toContain('inset-0');
      expect(tblWash.className).not.toContain('-inset-x-1.5');
      viewTbl.unmount();
    } finally {
      waapi.restore();
    }
  });

  it('(citations) excludes citation source offsets from block signatures so unchanged trailing paragraphs with links/SecretRequestCard keep their DOM nodes', () => {
    const link = '[example.com](https://example.com/docs)';
    const tail = '末尾不变段：请先查看 [帮助](https://example.com/help) 并填写 $<OPENAI_KEY> 后继续。';
    const text1 = `第一段：${link}。\n\n${tail}`;
    const text2 = `第一段加长后的说明文字，使后续所有源码偏移量都整体右移：${link}。\n\n${tail}`;
    const bindingFor = (text: string): CitationBinding => {
      const start = text.indexOf(link);
      return {
        bound: [
          {
            source: { index: 1, url: 'https://example.com/docs', label: 'example.com' },
            spans: [[start, start + link.length]],
          },
        ],
        legacy: [],
      };
    };

    const wrap = (content: string) => (
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown
            content={content}
            citations={bindingFor(content)}
            secretRequests
            stableBlocks
          />
        </MemoryRouter>
      </I18nextProvider>
    );

    const view = render(wrap(text1));
    const root = view.container.querySelector('.vr-markdown') as HTMLElement;
    expect(root.children).toHaveLength(2);
    const endBefore = root.children[1];
    const secretBtn = endBefore.querySelector('button') as HTMLButtonElement;
    expect(secretBtn).not.toBeNull();
    fireEvent.click(secretBtn);
    const inputBefore = screen.getByTestId('secret-draft-input') as HTMLInputElement;
    fireEvent.change(inputBefore, { target: { value: 'sk-citation-shift-draft' } });

    view.rerender(wrap(text2));
    expect(root.children).toHaveLength(2);
    expect(root.children[1]).toBe(endBefore);
    const inputAfter = screen.getByTestId('secret-draft-input') as HTMLInputElement;
    expect(inputAfter).toBe(inputBefore);
    expect(inputAfter.value).toBe('sk-citation-shift-draft');
    view.unmount();
  });

  it('(image-find) excludes dataFindRanges from block signatures so Find on image alt text + rewrite keeps unchanged paragraph DOM nodes', () => {
    const tail = '![回归图表](/api/media/tok_chart) 末尾不变段。';
    const text1 = `第一段旧文案。\n\n${tail}`;
    const text2 = `第一段改写后的新文案。\n\n${tail}`;

    const wrap = (content: string, findQuery?: string) => (
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown content={content} findQuery={findQuery} stableBlocks />
        </MemoryRouter>
      </I18nextProvider>
    );

    const view = render(wrap(text1));
    const root = view.container.querySelector('.vr-markdown') as HTMLElement;
    expect(root.children).toHaveLength(2);
    const endBefore = root.children[1];

    // Open Find matching the image's alt text (injects dataFindRanges on the img node),
    // then rewrite the first paragraph while Find stays open.
    view.rerender(wrap(text1, '回归图表'));
    expect(root.children[1]).toBe(endBefore);

    view.rerender(wrap(text2, '回归图表'));
    expect(root.children).toHaveLength(2);
    expect(root.children[1]).toBe(endBefore);
    view.unmount();
  });
});
