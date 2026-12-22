/** @vitest-environment jsdom */
import { createRef, type ComponentProps } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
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
  resources: { en: { translation: en } },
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

function renderTranscript(over: Partial<TranscriptProps>) {
  const followingTailRef = createRef<boolean>() as React.MutableRefObject<boolean>;
  followingTailRef.current = true;
  const session = normalizeSessionInfo({ remote: false, revise_latest: true });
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
});
