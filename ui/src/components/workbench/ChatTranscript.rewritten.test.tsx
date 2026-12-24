/** @vitest-environment jsdom */
import { createRef, type ComponentProps } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { createVisitRevisionTracker, REVISION_SHOWN_DWELL_MS } from '../../lib/messageRevision';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { mergeById } from '../../lib/transcriptOrder';

const markdownRenders = vi.hoisted(() => [] as string[]);

vi.mock('../ui/markdown', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../ui/markdown')>();
  const RealMarkdown = actual.Markdown;
  return {
    ...actual,
    Markdown: (props: ComponentProps<typeof actual.Markdown>) => {
      markdownRenders.push(props.content);
      return <RealMarkdown {...props} />;
    },
  };
});
vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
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

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

function makeMessage(id: string, over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id,
    scope_id: 'scope_1',
    session_id: 'ses_wiring',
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
    created_at: '2026-12-22T07:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    delivered_at: null,
    read_at: '2026-12-22T07:01:00Z',
    ...over,
  };
}

type TranscriptProps = ComponentProps<typeof Transcript>;

function renderTranscript(
  over: Partial<TranscriptProps>,
  options: { reviseLatest?: boolean } = {},
) {
  const followingTailRef = createRef<boolean>() as React.MutableRefObject<boolean>;
  followingTailRef.current = true;
  const session = normalizeSessionInfo({
    remote: false,
    revise_latest: options.reviseLatest ?? true,
  });
  const baseProps: TranscriptProps = {
    messages: [],
    session: {
      id: 'ses_wiring',
      scope_id: 'scope_1',
      project_id: null,
      title: 'PM',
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
      created_at: '2026-12-22T07:00:00Z',
      updated_at: '2026-12-22T07:00:00Z',
      last_active_at: '2026-12-22T07:00:00Z',
      metadata: {},
    } as WorkbenchSession,
    agentDisplayName: 'PM',
    working: false,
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
    onQuickReply: vi.fn(),
    onFailureRetry: vi.fn(),
    provisionRequestsByMessage: new Map(),
    onVaultRequestResolved: vi.fn(),
    onQuoteSelection: vi.fn(),
    onAskInNewSession: vi.fn(),
    readOnly: false,
    followingTailRef,
    ...over,
  };

  const wrap = (props: TranscriptProps) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={session}>
            <Transcript {...props} />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );

  const view = render(wrap(baseProps));
  return {
    ...view,
    rerenderProps: (next: Partial<TranscriptProps>) => {
      Object.assign(baseProps, next);
      view.rerender(wrap({ ...baseProps }));
    },
  };
}

describe('ChatTranscript revise-latest prop wiring and render isolation', () => {
  beforeEach(() => {
    markdownRenders.length = 0;
    vi.useFakeTimers();
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('wires unreadHydrated into MessageRow so a stale stored row never shows or latches the since-line before bootstrap hydrates', () => {
    const visit = createVisitRevisionTracker();
    const stored = makeMessage('m_rev2', {
      revision: 2,
      revised_at: '2026-12-22T07:42:00Z',
      seen_revision: null,
    });

    const view = renderTranscript({
      messages: [stored],
      visitRevisions: visit,
      unreadHydrated: false,
    });
    expect(view.container.querySelector('[data-since-line]')).toBeNull();

    // Bootstrap lands saying revision 2 was already seen on another device -> line stays absent.
    const hydrated = mergeById([stored], [{ ...stored, seen_revision: 2 }]);
    view.rerenderProps({ messages: hydrated, unreadHydrated: true });
    expect(view.container.querySelector('[data-since-line]')).toBeNull();
  });

  it('wires surfaceVisible only to rows with revision > 1 (flipping focus renders 0 plain rows and gates shown reporting)', () => {
    const observed: Array<{
      target: Element;
      callback: IntersectionObserverCallback;
      disconnected: boolean;
    }> = [];
    class MockIntersectionObserver implements IntersectionObserver {
      readonly root = null;
      readonly rootMargin = '';
      readonly thresholds = [0];
      private readonly cb: IntersectionObserverCallback;
      private entry: { target: Element; callback: IntersectionObserverCallback; disconnected: boolean } | null =
        null;

      constructor(cb: IntersectionObserverCallback) {
        this.cb = cb;
      }

      observe(target: Element) {
        this.entry = { target, callback: this.cb, disconnected: false };
        observed.push(this.entry);
      }
      unobserve() {}
      disconnect() {
        if (this.entry) this.entry.disconnected = true;
      }
      takeRecords(): IntersectionObserverEntry[] {
        return [];
      }
    }
    vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);

    const onRevisionShown = vi.fn();
    const visit = createVisitRevisionTracker();
    const plainUnrevised = makeMessage('m_plain_0', { text: 'Plain unrevised' });
    const plainRev1 = makeMessage('m_plain_1', { revision: 1, text: 'Plain rev 1' });
    const rewrittenRev2 = makeMessage('m_rev_2', {
      revision: 2,
      revised_at: '2026-12-22T07:42:00Z',
      seen_revision: null,
      text: 'Rewritten rev 2',
    });
    const messages = [plainUnrevised, plainRev1, rewrittenRev2];

    const view = renderTranscript({
      messages,
      visitRevisions: visit,
      onRevisionShown,
      unreadHydrated: true,
      surfaceVisible: false,
    });

    // While unfocused (`surfaceVisible: false`), no observer attaches and nothing reports.
    expect(observed).toHaveLength(0);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(onRevisionShown).not.toHaveBeenCalled();

    // Clear initial mount renders, then flip `surfaceVisible` false -> true -> false -> true.
    markdownRenders.length = 0;
    view.rerenderProps({ surfaceVisible: true });

    // Plain rows (unrevised and rev 1) did NOT re-render; only rev 2 received the prop change.
    expect(markdownRenders).not.toContain('Plain unrevised');
    expect(markdownRenders).not.toContain('Plain rev 1');
    expect(markdownRenders).toContain('Rewritten rev 2');

    // Observer attached on return and reports once after 500 ms continuous intersection.
    expect(observed).toHaveLength(1);
    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('m_rev_2', 2);
  });

  it('live-run picture 12-a-after-split: restored row below has no since-line, successor draws mint with live buttons, ordinary output stays grey', () => {
    const visit = createVisitRevisionTracker();
    const restored = makeMessage('m_split_1', {
      text: '试用登录已经改好，复验约在周二上午十点。帮助文档也写完了，截图用的是浅色。\n\n现在只差复验。上线改到周三，还是先上不含试用登录的那一半？我的建议：改到周三。',
      revision: 3,
      revised_at: new Date(2026, 11, 23, 3, 58, 0).toISOString(),
      read_at: new Date(2026, 11, 23, 3, 56, 0).toISOString(),
      seen_revision: 1,
      content: { quick_replies: ['改到周三', '先上一半'], quick_reply_chosen: '先上一半' },
    });
    const userReply = makeMessage('u_split_1', {
      author: 'user',
      type: 'user',
      source: 'user',
      text: '先上一半',
    });
    const successor = makeMessage('m_split_succ', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '复验提前做完了，通过。清单上没有剩下的事，整个流程周一就能上。\n\n周一上午十点发布，可以吗？',
      content: { quick_replies: ['可以，周一十点', '还是周三'] },
    });
    const ordinaryOutput = makeMessage('m_plain_out', {
      type: 'output',
      revision: undefined,
      text: '中间检查完成，继续处理。',
    });

    const view = renderTranscript({
      messages: [restored, userReply, successor, ordinaryOutput],
      visitRevisions: visit,
      unreadHydrated: true,
    });

    // Restored row above user's reply never shows since-line.
    const restoredEl = view.container.querySelector('[data-message-id="m_split_1"]')!;
    expect(restoredEl.querySelector('[data-since-line]')).toBeNull();

    // Successor draws as mint Bot reply with live buttons.
    const succEl = view.container.querySelector('[data-message-id="m_split_succ"]')!;
    expect(succEl.querySelector('[data-message-bubble]')?.className).toContain('bg-mint');
    expect(succEl.querySelectorAll('button')).toHaveLength(2);

    // Ordinary output stays grey.
    const plainEl = view.container.querySelector('[data-message-id="m_plain_out"]')!;
    expect(plainEl.querySelector('[data-message-bubble]')?.className).not.toContain('bg-mint');
    expect(plainEl.querySelector('[data-message-bubble]')?.className).toContain('bg-foreground/[0.03]');
  });

  it('live-run picture 26-a-split-withdrawn: restored row above user reply has no since-line (still reports shown), and withdrawn successor draws head-only stamp with no dash', () => {
    const observed: Array<{ target: Element; callback: IntersectionObserverCallback }> = [];
    class MockIntersectionObserver implements IntersectionObserver {
      readonly root = null;
      readonly rootMargin = '';
      readonly thresholds = [0];
      private readonly cb: IntersectionObserverCallback;
      constructor(cb: IntersectionObserverCallback) {
        this.cb = cb;
      }
      observe(target: Element) {
        observed.push({ target, callback: this.cb });
      }
      unobserve() {}
      disconnect() {}
      takeRecords(): IntersectionObserverEntry[] {
        return [];
      }
    }
    vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);

    const onRevisionShown = vi.fn();
    const visit = createVisitRevisionTracker();
    const restored = makeMessage('m_w_orig', {
      text: '试用登录已经改好，复验约在周二上午十点。',
      revision: 5,
      revised_at: new Date(2026, 11, 23, 4, 13, 0).toISOString(),
      read_at: new Date(2026, 11, 23, 4, 12, 0).toISOString(),
      seen_revision: 1,
      content: { quick_replies: ['改到周三', '先上一半'], quick_reply_chosen: '先上一半' },
    });
    const userReply = makeMessage('u_w_reply', {
      author: 'user',
      type: 'user',
      source: 'user',
      text: '先上一半',
    });
    const withdrawnSuccessor = makeMessage('m_w_succ', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      withdrawn: true,
      revised_at: new Date(2026, 11, 23, 4, 13, 36).toISOString(),
      text: '',
      content: {},
    });

    const view = renderTranscript({
      messages: [restored, userReply, withdrawnSuccessor],
      visitRevisions: visit,
      onRevisionShown,
      unreadHydrated: true,
    });

    const restoredEl = view.container.querySelector('[data-message-id="m_w_orig"]')!;
    expect(restoredEl.querySelector('[data-since-line]')).toBeNull();
    expect(restoredEl.querySelector('[data-revision-end-sentinel]')).not.toBeNull();

    // Still reports shown revision for the restored row.
    expect(observed).toHaveLength(1);
    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('m_w_orig', 5);

    // Withdrawn successor is head-only with timestamped stamp, no bubble, no dash.
    const succEl = view.container.querySelector('[data-message-id="m_w_succ"]')!;
    expect(succEl.querySelector('[data-message-withdrawn]')).not.toBeNull();
    expect(succEl.querySelector('[data-message-bubble]')).toBeNull();
    expect(succEl.querySelector('[data-head-stamp]')?.textContent).toContain('04:13');
    expect(succEl.textContent).not.toContain('—');
  });

  it('live-run picture 23-a-after-restart & latched since-line removal: latched since-line disappears once user reply arrives below it', () => {
    const visit = createVisitRevisionTracker();
    const rewritten = makeMessage('m_restart', {
      text: '试用登录已经改好，复验约在周二上午十点。',
      revision: 3,
      revised_at: new Date(2026, 11, 23, 4, 9, 0).toISOString(),
      read_at: new Date(2026, 11, 23, 4, 8, 0).toISOString(),
      seen_revision: 1,
      content: { quick_replies: ['改到周三', '先上一半'] },
    });

    // Before user replies -> since-line is rendered and latched in visitRevisions.
    const view = renderTranscript({
      messages: [rewritten],
      visitRevisions: visit,
      unreadHydrated: true,
    });
    expect(
      view.container.querySelector('[data-message-id="m_restart"] [data-since-line]'),
    ).not.toBeNull();

    // User's reply + successor + Bot follow-up land -> latched since-line goes immediately,
    // and successor renders as a mint Bot bubble.
    const userReply = makeMessage('u_restart', {
      author: 'user',
      type: 'user',
      source: 'user',
      text: '先上一半',
    });
    const successor = makeMessage('m_restart_succ', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '复验提前做完了，通过。',
      content: { quick_replies: ['可以，周一十点', '还是周三'] },
    });
    const followUp = makeMessage('m_restart_follow', {
      text: '好的，先上不含试用登录的那一半。',
    });
    view.rerenderProps({
      messages: [
        { ...rewritten, content: { quick_replies: ['改到周三', '先上一半'], quick_reply_chosen: '先上一半' } },
        userReply,
        successor,
        followUp,
      ],
    });

    expect(
      view.container.querySelector('[data-message-id="m_restart"] [data-since-line]'),
    ).toBeNull();
    expect(
      view.container.querySelector('[data-message-id="m_restart_succ"] [data-message-bubble]')
        ?.className,
    ).toContain('bg-mint');
  });

  it('switch off: empty withdrawn successor draws head-only Withdrawn without time or dash, while buttons-only/text-only successors draw mint', () => {
    const emptyWithdrawnSucc = makeMessage('m_off_withdrawn', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      withdrawn: undefined,
      revised_at: undefined,
      text: '',
      content: {},
    });
    const buttonsOnlySucc = makeMessage('m_off_btns', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '',
      content: { quick_replies: ['Option A'] },
    });
    const textOnlySucc = makeMessage('m_off_text', {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: 'Updated answer',
      content: {},
    });

    const view = renderTranscript(
      {
        messages: [emptyWithdrawnSucc, buttonsOnlySucc, textOnlySucc],
        unreadHydrated: true,
      },
      { reviseLatest: false },
    );

    const wEl = view.container.querySelector('[data-message-id="m_off_withdrawn"]')!;
    expect(wEl.querySelector('[data-message-withdrawn]')).not.toBeNull();
    expect(wEl.querySelector('[data-message-bubble]')).toBeNull();
    expect(wEl.querySelector('[data-head-stamp]')?.textContent).toBe(en.chat.withdrawnStampNoTime);
    expect(wEl.textContent).not.toContain('—');

    const bEl = view.container.querySelector('[data-message-id="m_off_btns"]')!;
    expect(bEl.querySelector('[data-message-withdrawn]')).toBeNull();
    expect(bEl.querySelector('button')?.textContent).toBe('Option A');

    const tEl = view.container.querySelector('[data-message-id="m_off_text"]')!;
    expect(tEl.querySelector('[data-message-withdrawn]')).toBeNull();
    expect(tEl.querySelector('[data-message-bubble]')?.className).toContain('bg-mint');
  });
});
