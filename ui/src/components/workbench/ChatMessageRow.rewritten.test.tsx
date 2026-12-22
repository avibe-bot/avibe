// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import {
  createVisitRevisionTracker,
  REVISING_CEILING_MS,
  type VisitRevisionTracker,
} from '../../lib/messageRevision';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { MessageRow } from './ChatMessageRow';

function makeI18n(lng: 'zh' | 'en') {
  const inst = createInstance();
  void inst.use(initReactI18next).init({
    lng,
    fallbackLng: 'en',
    resources: {
      en: { translation: en },
      zh: { translation: zh },
    },
    interpolation: { escapeValue: false },
  });
  return inst;
}

function makeBotMessage(over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id: 'msg_bot_1',
    scope_id: 'scope_1',
    session_id: 'ses_bot',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: 'pm',
    native_message_id: null,
    parent_native_message_id: null,
    text: 'The launch is moved to Wednesday; the checklist is updated.',
    content: {},
    metadata: {},
    created_at: new Date(2026, 11, 22, 14, 0, 0).toISOString(),
    updated_at: new Date(2026, 11, 22, 14, 0, 0).toISOString(),
    delivered_at: null,
    read_at: new Date(2026, 11, 22, 14, 5, 0).toISOString(),
    ...over,
  };
}

function renderRow(
  message: WorkbenchMessage,
  options: {
    lng?: 'zh' | 'en';
    reviseLatest?: boolean;
    replyBotName?: string;
    onQuickReply?: (messageId: string, choice: string) => void;
    visitRevisions?: VisitRevisionTracker;
    onRevisionShown?: (messageId: string, revision: number) => void;
  } = {},
) {
  const {
    lng = 'zh',
    reviseLatest = true,
    replyBotName = '产品经理',
    onQuickReply = vi.fn(),
    visitRevisions,
    onRevisionShown,
  } = options;
  const i18n = makeI18n(lng);
  const session = normalizeSessionInfo({ remote: false, revise_latest: reviseLatest });

  const ui = (nextMessage: WorkbenchMessage, nextVisitRevisions = visitRevisions) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={session}>
            <MessageRow
              message={nextMessage}
              replyBotName={replyBotName}
              messageFontSize={13}
              onQuickReply={onQuickReply}
              visitRevisions={nextVisitRevisions}
              onRevisionShown={onRevisionShown}
            />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );

  const result = render(ui(message));
  return {
    ...result,
    onQuickReply,
    rerenderMessage: (nextMessage: WorkbenchMessage, nextVisitRevisions = visitRevisions) =>
      result.rerender(ui(nextMessage, nextVisitRevisions)),
  };
}

describe('ChatMessageRow rewritten / revising / withdrawn states', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 22, 16, 0, 0)); // local 2026-12-22 16:00
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('ignores all revision fields when the revise_latest switch is off', () => {
    const sameDayRevised = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const message = makeBotMessage({
      revision: 2,
      revised_at: sameDayRevised,
      revising: 'op_1',
      withdrawn: true,
      seen_revision: null,
      content: { quick_replies: ['Option A', 'Option B'] },
    });
    const onQuickReply = vi.fn();
    const { container } = renderRow(message, {
      lng: 'zh',
      reviseLatest: false,
      onQuickReply,
    });

    expect(container.querySelector('[data-head-stamp]')).toBeNull();
    expect(container.querySelector('[data-since-line]')).toBeNull();
    expect(container.querySelector('[data-message-bubble]')).not.toBeNull();
    const button = screen.getByRole('button', { name: 'Option A' });
    expect((button as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(button);
    expect(onQuickReply).toHaveBeenCalledWith('msg_bot_1', 'Option A');
  });

  it('shows no head stamp for plain revision 1 or absent revision', () => {
    const { container } = renderRow(makeBotMessage({ revision: 1, revised_at: null }), {
      lng: 'zh',
    });
    expect(container.querySelector('[data-head-stamp]')).toBeNull();
    expect(container.querySelector('[data-since-line]')).toBeNull();
  });

  it('renders same-day and other-day rewritten head stamps in zh and en', () => {
    const sameDay = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const otherDay = new Date(2026, 9, 31, 17, 40, 0).toISOString();

    const zhSame = renderRow(
      makeBotMessage({ revision: 2, revised_at: sameDay, seen_revision: 2 }),
      { lng: 'zh' },
    );
    expect(zhSame.container.querySelector('[data-head-stamp]')?.textContent).toBe('15:42 改写');
    zhSame.unmount();

    const zhOther = renderRow(
      makeBotMessage({ revision: 2, revised_at: otherDay, seen_revision: 2 }),
      { lng: 'zh' },
    );
    expect(zhOther.container.querySelector('[data-head-stamp]')?.textContent).toBe(
      '10-31 17:40 改写',
    );
    zhOther.unmount();

    const enSame = renderRow(
      makeBotMessage({ revision: 2, revised_at: sameDay, seen_revision: 2 }),
      { lng: 'en', replyBotName: 'Product lead' },
    );
    expect(enSame.container.querySelector('[data-head-stamp]')?.textContent).toBe(
      'Rewritten 15:42',
    );
    enSame.unmount();

    const enOther = renderRow(
      makeBotMessage({ revision: 2, revised_at: otherDay, seen_revision: 2 }),
      { lng: 'en', replyBotName: 'Product lead' },
    );
    expect(enOther.container.querySelector('[data-head-stamp]')?.textContent).toBe(
      'Rewritten 10-31 17:40',
    );
  });

  it('renders the rewriting stamp in flight, locks quick replies readOnly, and drops after 30 s', () => {
    const onQuickReply = vi.fn();
    const inFlight = makeBotMessage({
      revision: 1,
      revised_at: null,
      revising: 'op_live_1',
      text: 'Original words remain readable.',
      content: { quick_replies: ['按建议，用浅色', '用深色'] },
    });

    const { container, unmount } = renderRow(inFlight, { lng: 'zh', onQuickReply });
    expect(container.querySelector('[data-head-stamp]')?.textContent).toBe('正在改写…');
    expect(screen.getByText('Original words remain readable.')).toBeTruthy();

    const btn = screen.getByRole('button', { name: '按建议，用浅色' }) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
    fireEvent.click(btn);
    expect(onQuickReply).not.toHaveBeenCalled();

    // After the 30 s ceiling, the UI drops the stale in-flight indicator locally.
    act(() => {
      vi.advanceTimersByTime(REVISING_CEILING_MS);
    });
    expect(container.querySelector('[data-head-stamp]')).toBeNull();
    expect(btn.disabled).toBe(false);
    unmount();

    // English copy check
    const enView = renderRow(inFlight, { lng: 'en', replyBotName: 'Product lead' });
    expect(enView.container.querySelector('[data-head-stamp]')?.textContent).toBe('Rewriting…');
  });

  it('renders withdrawn rows with head only, no bubble, no buttons, and an invisible rhythm foot', () => {
    const withdrawnAt = new Date(2026, 11, 22, 15, 48, 0).toISOString();
    const withdrawn = makeBotMessage({
      revision: 2,
      revised_at: withdrawnAt,
      withdrawn: true,
      text: '',
      content: { quick_replies: ['Should never render'] },
    });

    const zhView = renderRow(withdrawn, { lng: 'zh' });
    expect(zhView.container.querySelector('[data-message-withdrawn]')).not.toBeNull();
    expect(zhView.container.querySelector('[data-head-stamp]')?.textContent).toBe('15:48 撤回');
    expect(zhView.container.querySelector('[data-message-bubble]')).toBeNull();
    expect(zhView.container.querySelector('[data-since-line]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Should never render' })).toBeNull();
    // Foot placeholder is kept invisible so rows keep their rhythm.
    const hiddenFoot = zhView.container.querySelector('span[aria-hidden="true"].invisible');
    expect(hiddenFoot).not.toBeNull();
    zhView.unmount();

    const enView = renderRow(withdrawn, { lng: 'en', replyBotName: 'Product lead' });
    expect(enView.container.querySelector('[data-head-stamp]')?.textContent).toBe(
      'Withdrawn 15:48',
    );
    expect(enView.container.querySelector('[data-message-bubble]')).toBeNull();
  });

  it('orders the head as name -> rewrite stamp -> context-edit tag with truncation only on the name', () => {
    const otherDay = new Date(2026, 9, 31, 17, 40, 0).toISOString();
    const bothMarks = makeBotMessage({
      revision: 2,
      revised_at: otherDay,
      seen_revision: 2,
      edited: true,
    });

    const zhView = renderRow(bothMarks, {
      lng: 'zh',
      replyBotName: '一个非常非常长的产品经理名字用来验证截断顺序',
    });
    const head = zhView.container.querySelector('[data-transcript-head]')!;
    const children = Array.from(head.children);
    // [0]: avatar, [1]: name, [2]: HeadStamp, [3]: context-edit tag
    expect(children).toHaveLength(4);
    expect(children[1].className).toContain('min-w-0');
    expect(children[1].className).toContain('truncate');
    expect(children[2].hasAttribute('data-head-stamp')).toBe(true);
    expect(children[2].className).toContain('shrink-0');
    expect(children[2].className).toContain('whitespace-nowrap');
    expect(children[2].textContent).toBe('10-31 17:40 改写');
    expect(children[3].hasAttribute('data-message-edited')).toBe(true);
    expect(children[3].className).toContain('shrink-0');
    expect(children[3].textContent).toBe('已编辑');
    zhView.unmount();

    const enView = renderRow(bothMarks, { lng: 'en', replyBotName: 'Product lead' });
    expect(enView.container.querySelector('[data-head-stamp]')?.textContent).toBe(
      'Rewritten 10-31 17:40',
    );
    expect(enView.container.querySelector('[data-message-edited]')?.textContent).toBe('Edited');
  });

  it('renders the since-line as the LAST child inside the bubble in zh and en, and keeps it for the visit after seen_revision catches up', () => {
    const revisedAt = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const rewritten = makeBotMessage({
      revision: 2,
      revised_at: revisedAt,
      read_at: new Date(2026, 11, 22, 14, 5, 0).toISOString(),
      seen_revision: null,
    });

    const visit1 = createVisitRevisionTracker();
    const zhView = renderRow(rewritten, { lng: 'zh', visitRevisions: visit1 });
    const bubble = zhView.container.querySelector('[data-message-bubble]')!;
    const sinceLine = zhView.container.querySelector('[data-since-line]')!;
    expect(sinceLine).not.toBeNull();
    expect(bubble.lastElementChild).toBe(sinceLine);
    expect(sinceLine.textContent).toBe('你上次看过之后改写过');

    // Same visit: seen_revision catches up from a later fetch -> line STAYS.
    zhView.rerenderMessage({ ...rewritten, seen_revision: 2 }, visit1);
    expect(zhView.container.querySelector('[data-since-line]')?.textContent).toBe(
      '你上次看过之后改写过',
    );

    // Next visit (new tracker): line is GONE.
    const visit2 = createVisitRevisionTracker();
    zhView.rerenderMessage({ ...rewritten, seen_revision: 2 }, visit2);
    expect(zhView.container.querySelector('[data-since-line]')).toBeNull();
    zhView.unmount();

    // English copy check
    const enView = renderRow(rewritten, { lng: 'en', replyBotName: 'Product lead' });
    expect(enView.container.querySelector('[data-since-line]')?.textContent).toBe(
      'Rewritten since you last looked',
    );
  });

  it('reports (messageId, revision) via IntersectionObserver on SinceLine when due and on the end sentinel otherwise', () => {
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

    const revisedAt = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const onRevisionShown = vi.fn();

    // Case 1: since-line due -> observes [data-since-line] directly.
    const dueMsg = makeBotMessage({
      id: 'msg_due',
      revision: 2,
      revised_at: revisedAt,
      read_at: new Date(2026, 11, 22, 14, 5, 0).toISOString(),
      seen_revision: null,
    });
    const view1 = renderRow(dueMsg, { lng: 'en', onRevisionShown });
    expect(observed).toHaveLength(1);
    expect(observed[0].target.hasAttribute('data-since-line')).toBe(true);

    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('msg_due', 2);
    expect(observed[0].disconnected).toBe(true);
    view1.unmount();

    // Case 2: since-line NOT due (watched land) -> observes [data-revision-end-sentinel].
    observed.length = 0;
    onRevisionShown.mockReset();
    const visit = createVisitRevisionTracker();
    visit.noteWatchedLand('msg_watched', 3);
    const watchedMsg = makeBotMessage({
      id: 'msg_watched',
      revision: 3,
      revised_at: revisedAt,
      read_at: new Date(2026, 11, 22, 14, 5, 0).toISOString(),
      seen_revision: null,
    });
    const view2 = renderRow(watchedMsg, {
      lng: 'en',
      visitRevisions: visit,
      onRevisionShown,
    });
    expect(view2.container.querySelector('[data-since-line]')).toBeNull();
    expect(observed).toHaveLength(1);
    expect(observed[0].target.hasAttribute('data-revision-end-sentinel')).toBe(true);

    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('msg_watched', 3);
    expect(observed[0].disconnected).toBe(true);
  });
});
