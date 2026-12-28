// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import {
  applyMessageUpdateById,
  createVisitRevisionTracker,
  REVISION_SHOWN_DWELL_MS,
  type VisitRevisionTracker,
} from '../../lib/messageRevision';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { mergeById } from '../../lib/transcriptOrder';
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
    onQuickReply?: (messageId: string, choice: string) => boolean | void;
    visitRevisions?: VisitRevisionTracker;
    onRevisionShown?: (messageId: string, revision: number) => void;
    transcriptHydrated?: boolean;
    surfaceVisible?: boolean;
    answeredByLaterUser?: boolean;
  } = {},
) {
  const {
    lng = 'zh',
    reviseLatest = true,
    replyBotName = '产品经理',
    onQuickReply = vi.fn(() => true),
    visitRevisions,
    onRevisionShown,
    transcriptHydrated = true,
    surfaceVisible = true,
    answeredByLaterUser = false,
  } = options;
  const i18n = makeI18n(lng);
  const session = normalizeSessionInfo({ remote: false, revise_latest: reviseLatest });

  const ui = (
    nextMessage: WorkbenchMessage,
    overrides: {
      visitRevisions?: VisitRevisionTracker;
      transcriptHydrated?: boolean;
      surfaceVisible?: boolean;
      answeredByLaterUser?: boolean;
    } = {},
  ) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={session}>
            <MessageRow
              message={nextMessage}
              replyBotName={replyBotName}
              messageFontSize={13}
              onQuickReply={onQuickReply}
              visitRevisions={overrides.visitRevisions ?? visitRevisions}
              onRevisionShown={onRevisionShown}
              transcriptHydrated={overrides.transcriptHydrated ?? transcriptHydrated}
              surfaceVisible={overrides.surfaceVisible ?? surfaceVisible}
              answeredByLaterUser={overrides.answeredByLaterUser ?? answeredByLaterUser}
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
    rerenderMessage: (
      nextMessage: WorkbenchMessage,
      overrides: {
        visitRevisions?: VisitRevisionTracker;
        transcriptHydrated?: boolean;
        surfaceVisible?: boolean;
        answeredByLaterUser?: boolean;
      } = {},
    ) => result.rerender(ui(nextMessage, overrides)),
  };
}

describe('ChatMessageRow rewritten and withdrawn states', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 22, 16, 0, 0)); // local 2026-12-22 16:00
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('ignores all revision fields and leaves head classes identical to today when the revise_latest switch is off', () => {
    const sameDayRevised = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const message = makeBotMessage({
      revision: 2,
      revised_at: sameDayRevised,
      withdrawn: true,
      edited: true,
      seen_revision: null,
      content: { quick_replies: ['Option A', 'Option B'] },
    });
    const onQuickReply = vi.fn();
    const { container } = renderRow(message, {
      lng: 'zh',
      reviseLatest: false,
      onQuickReply,
    });

    const head = container.querySelector('[data-transcript-head]')!;
    expect(head.className).not.toContain('max-w-full');
    const nameEl = head.children[1];
    expect(nameEl.className).not.toContain('min-w-0');
    expect(nameEl.className).not.toContain('truncate');
    // Edited in the context page is another matter, and is said with the switch off too.
    expect(container.querySelector('[data-message-edited]')).not.toBeNull();
    expect(container.querySelector('[data-message-rewritten]')).toBeNull();
    expect(container.querySelector('[data-head-stamp]')).toBeNull();
    expect(container.querySelector('[data-since-line]')).toBeNull();
    expect(container.querySelector('[data-message-bubble]')).not.toBeNull();
    const button = screen.getByRole('button', { name: 'Option A' });
    expect((button as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(button);
    expect(onQuickReply).toHaveBeenCalledWith('msg_bot_1', 'Option A');
  });

  it('marks nothing on plain revision 1, and keeps the truncation classes of the head', () => {
    const { container } = renderRow(makeBotMessage({ revision: 1, revised_at: null, edited: true }), {
      lng: 'zh',
    });
    const head = container.querySelector('[data-transcript-head]')!;
    expect(head.className).toContain('max-w-full');
    expect(head.children[1].className).toContain('min-w-0');
    expect(head.children[1].className).toContain('truncate');
    expect(container.querySelector('[data-message-rewritten]')).toBeNull();
    expect(container.querySelector('[data-head-stamp]')).toBeNull();
    expect(container.querySelector('[data-since-line]')).toBeNull();
  });

  it('marks nothing on a message put back to the words he had read, and marks it again once it is really rewritten', () => {
    const revisedAt = new Date(2026, 11, 22, 15, 42, 0).toISOString();
    const back = renderRow(makeBotMessage({ revision: 3, revised_at: revisedAt, revision_restored: true, seen_revision: 1, read_at: new Date(2026, 11, 22, 15, 0, 0).toISOString() }), { lng: 'zh' });
    expect(back.container.querySelector('[data-message-rewritten]')).toBeNull();
    // Nor does it say so to a device that has not shown this version yet.
    expect(back.container.querySelector('[data-since-line]')).toBeNull();
    back.unmount();
    const rewritten = renderRow(makeBotMessage({ revision: 4, revised_at: revisedAt, seen_revision: 4 }), { lng: 'zh' });
    expect(rewritten.container.querySelector('[data-message-rewritten]')?.textContent).toBe('改过');
  });

  it.each([['zh', '改过'], ['en', 'Rewritten']] as const)('says %s that it was rewritten in the line under the bubble, before the time, and nothing in the head', (lng, word) => {
    const revisedAt = new Date(2026, 11, 22, 15, 42, 7).toISOString();
    const { container } = renderRow(makeBotMessage({ revision: 2, revised_at: revisedAt, seen_revision: 2 }), { lng });
    const mark = container.querySelector('[data-message-rewritten]')!;
    expect(mark.textContent).toBe(word);
    // When the last change was, for a mouse that rests on it.
    expect(mark.getAttribute('title')).toBe('2026-12-22 15:42:07');
    expect(mark.className).toContain('text-foreground/80');
    const line = mark.parentElement!;
    expect(line.hasAttribute('data-message-time')).toBe(true);
    expect(line.previousElementSibling?.hasAttribute('data-message-bubble')).toBe(true);
    // The mark always stands; the time after it comes with the pointer, as on every message.
    expect(mark.className).not.toContain('opacity-0');
    expect(mark.nextElementSibling?.className).toContain('opacity-0');
    const head = container.querySelector('[data-transcript-head]')!;
    expect(head.children).toHaveLength(2);
    expect(head.querySelector('[data-head-stamp]')).toBeNull();
  });

  it('stays one still element through five changes in a row', () => {
    const at = (second: number) => new Date(2026, 11, 22, 15, 42, second).toISOString();
    const changed = (revision: number) => makeBotMessage({ revision, revised_at: at(revision), seen_revision: revision, text: `Version ${revision}` });
    const view = renderRow(changed(2), { lng: 'zh' });
    const mark = view.container.querySelector('[data-message-rewritten]')!;
    const { className } = mark;
    const seen: string[] = [];
    const observer = new MutationObserver((records) => seen.push(...records.map((record) => record.type)));
    observer.observe(mark, { childList: true, characterData: true, subtree: true });
    for (const revision of [3, 4, 5, 6]) view.rerenderMessage(changed(revision));
    seen.push(...observer.takeRecords().map((record) => record.type));
    observer.disconnect();
    expect(view.container.querySelector('[data-message-rewritten]')).toBe(mark);
    expect(mark.className).toBe(className);
    expect(seen).toEqual([]);
  });

  it('ignores any extra legacy in-flight field from a server and keeps buttons interactive', () => {
    const onQuickReply = vi.fn();
    const rowWithLegacyField = {
      ...makeBotMessage({
        revision: 1,
        revised_at: null,
        text: 'Original words remain readable.',
        content: { quick_replies: ['按建议，用浅色', '用深色'] },
      }),
      revising: 'op_legacy',
    } as WorkbenchMessage;

    const { container } = renderRow(rowWithLegacyField, { lng: 'zh', onQuickReply });
    expect(container.querySelector('[data-head-stamp]')).toBeNull();
    const btn = screen.getByRole('button', { name: '按建议，用浅色' }) as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
    fireEvent.click(btn);
    expect(onQuickReply).toHaveBeenCalledWith('msg_bot_1', '按建议，用浅色', 1);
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

  it('says both where both are true, rewritten first, in one form; the head keeps the name alone', () => {
    const { container } = renderRow(makeBotMessage({
      revision: 2, revised_at: new Date(2026, 9, 31, 17, 40, 0).toISOString(), seen_revision: 2, edited: true,
    }), { lng: 'zh', replyBotName: '一个非常非常长的产品经理名字用来验证截断顺序' });
    const head = container.querySelector('[data-transcript-head]')!;
    expect(head.children).toHaveLength(2);
    expect(head.children[1].className).toContain('truncate');
    const [rewritten, edited, time] = Array.from(container.querySelector('[data-message-time]')!.children);
    expect(rewritten.hasAttribute('data-message-rewritten')).toBe(true);
    expect(edited.hasAttribute('data-message-edited')).toBe(true);
    expect([rewritten.textContent, edited.textContent]).toEqual(['改过', '已编辑']);
    // In ink it is a way in to the earlier versions; in the time's grey it is a statement.
    expect([rewritten.tagName, edited.tagName]).toEqual(['BUTTON', 'SPAN']);
    expect(rewritten.className).toContain('text-foreground/80');
    expect(edited.className).toContain('text-muted');
    expect(time.className).toContain('font-mono');
    // Marks are not words of the conversation: a selection across bubbles leaves them out.
    for (const mark of [rewritten, edited]) expect(mark.className).toContain('select-none');
  });

  it('says nothing under a withdrawn message, also when it was edited before', () => {
    const { container } = renderRow(makeBotMessage({ revision: 3, revised_at: new Date(2026, 11, 22, 15, 48, 0).toISOString(), withdrawn: true, text: '', edited: true }), { lng: 'zh' });
    expect(container.querySelector('[data-head-stamp]')?.textContent).toBe('15:48 撤回');
    expect(container.querySelector('[data-message-edited], [data-message-rewritten]')).toBeNull();
  });

  it('gives his own edited message the same mark, after the time', () => {
    const { container } = renderRow(makeBotMessage({ author: 'user', source: 'user', type: 'user', edited: true, revision: undefined }), { lng: 'zh' });
    const mark = container.querySelector('[data-message-edited]')!;
    expect(mark.textContent).toBe('已编辑');
    expect(mark.querySelector('svg')).not.toBeNull();
    expect([mark.tagName, mark.className.includes('text-muted')]).toEqual(['SPAN', true]);
    expect(mark.parentElement!.lastElementChild).toBe(mark);
  });

  it('turns the mark mint with a dot while the change is news to him, in words for a screen reader, for the whole visit after seen_revision catches up', () => {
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
    // It has left the bubble: the eye gets the colour and the dot, a screen reader the sentence instead of the word.
    expect(bubble.contains(sinceLine)).toBe(false);
    expect(sinceLine.textContent).toBe('你上次看过之后改写过');
    expect(sinceLine.className).toBe('sr-only');
    const mark = zhView.container.querySelector('[data-message-rewritten]')!;
    expect(mark.contains(sinceLine)).toBe(true);
    expect(mark.className).toContain('text-mint-ink');
    expect(mark.querySelector('.bg-mint')).not.toBeNull();
    expect(within(mark as HTMLElement).getByText('改过').getAttribute('aria-hidden')).toBe('true');

    // Same visit: seen_revision catches up from a later fetch -> line STAYS.
    zhView.rerenderMessage({ ...rewritten, seen_revision: 2 }, { visitRevisions: visit1 });
    expect(zhView.container.querySelector('[data-since-line]')?.textContent).toBe(
      '你上次看过之后改写过',
    );

    // Next visit (new tracker): line is GONE.
    const visit2 = createVisitRevisionTracker();
    zhView.rerenderMessage({ ...rewritten, seen_revision: 2 }, { visitRevisions: visit2 });
    expect(zhView.container.querySelector('[data-since-line]')).toBeNull();
    expect(zhView.container.querySelector('[data-message-rewritten]')).toBe(mark);
    expect(mark.className).toContain('text-foreground/80');
    zhView.unmount();

    // English copy check
    const enView = renderRow(rewritten, { lng: 'en', replyBotName: 'Product lead' });
    expect(enView.container.querySelector('[data-since-line]')?.textContent).toBe(
      'Rewritten since you last looked',
    );
  });

  it('keeps the answered quick-reply lock when a stale equal-revision list read lands after a tap', async () => {
    const visit = createVisitRevisionTracker();
    const initial = makeBotMessage({
      revision: 1,
      revised_at: null,
      content: { quick_replies: ['A', 'B'] },
    });
    const staleList = [{ ...initial }];
    let held = [initial];

    const view = renderRow(held[0], { lng: 'en', visitRevisions: visit });
    const btnA = screen.getByRole('button', { name: 'A' }) as HTMLButtonElement;
    const btnB = screen.getByRole('button', { name: 'B' }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(btnA);
    });
    held = applyMessageUpdateById(
      held,
      makeBotMessage({
        revision: 1,
        revised_at: null,
        content: { quick_replies: ['A', 'B'], quick_reply_chosen: 'A' },
      }),
    );
    view.rerenderMessage(held[0], { visitRevisions: visit });
    expect(btnB.disabled).toBe(true);

    // Older in-flight list read lands at the same revision without quick_reply_chosen -> buttons remain locked.
    held = mergeById(held, staleList);
    view.rerenderMessage(held[0], { visitRevisions: visit });
    expect(btnB.disabled).toBe(true);
  });

  it('does not show or latch the since-line while painted from a stale local store before bootstrap hydrates', () => {
    const visit2 = createVisitRevisionTracker();
    const stored = makeBotMessage({
      revision: 2,
      revised_at: new Date(2026, 11, 22, 15, 42, 0).toISOString(),
      read_at: new Date(2026, 11, 22, 14, 5, 0).toISOString(),
      seen_revision: null,
    });

    // Painted from local store before bootstrap finishes (`transcriptHydrated: false`): no line, nothing latched.
    const view = renderRow(stored, {
      lng: 'en',
      visitRevisions: visit2,
      transcriptHydrated: false,
    });
    expect(view.container.querySelector('[data-since-line]')).toBeNull();

    // Bootstrap lands saying revision 2 was already seen (`seen_revision: 2`, `transcriptHydrated: true`): line stays gone.
    const hydrated = mergeById([stored], [{ ...stored, seen_revision: 2 }])[0];
    view.rerenderMessage(hydrated, { visitRevisions: visit2, transcriptHydrated: true });
    expect(view.container.querySelector('[data-since-line]')).toBeNull();

    // Conversely, if bootstrap confirms revision 2 was NOT seen yet, hydrating reveals and latches the line.
    const visit3 = createVisitRevisionTracker();
    view.rerenderMessage(stored, { visitRevisions: visit3, transcriptHydrated: false });
    expect(view.container.querySelector('[data-since-line]')).toBeNull();
    view.rerenderMessage(stored, { visitRevisions: visit3, transcriptHydrated: true });
    expect(view.container.querySelector('[data-since-line]')?.textContent).toBe(
      'Rewritten since you last looked',
    );
  });

  it('reports (messageId, revision) after 500 ms continuous intersection while visible, cancels a 100 ms pass, and waits until surfaceVisible returns', () => {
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

    // Case 1: surfaceVisible === false (unfocused / occluded) -> does not observe or report; reports on return after 500 ms.
    const dueMsg = makeBotMessage({
      id: 'msg_due',
      revision: 2,
      revised_at: revisedAt,
      read_at: new Date(2026, 11, 22, 14, 5, 0).toISOString(),
      seen_revision: null,
    });
    const view1 = renderRow(dueMsg, { lng: 'en', onRevisionShown, surfaceVisible: false });
    expect(observed).toHaveLength(0);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(onRevisionShown).not.toHaveBeenCalled();

    // User returns -> the observer attaches to the end of the bubble.
    view1.rerenderMessage(dueMsg, { surfaceVisible: true });
    expect(observed).toHaveLength(1);
    expect(observed[0].target.hasAttribute('data-revision-end-sentinel')).toBe(true);

    // A 100 ms passing scroll is cancelled on leave and NOT reported.
    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(100);
      observed[0].callback(
        [{ isIntersecting: false, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(1000);
    });
    expect(onRevisionShown).not.toHaveBeenCalled();

    // Continuous 500 ms intersection reports once and disconnects.
    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS - 1);
    });
    expect(onRevisionShown).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('msg_due', 2);
    expect(observed[0].disconnected).toBe(true);
    view1.unmount();

    // Case 2: since-line NOT due (watched land) -> observes [data-revision-end-sentinel] and reports after 500 ms dwell.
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
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('msg_watched', 3);
    expect(observed[0].disconnected).toBe(true);
  });

  it('draws revision_successor rows as mint Bot replies (switch on & off), withdrawn successors head-only (with time when on, without time when off), keeps buttons-only/text-only non-empty, and keeps ordinary output grey', () => {
    const revisedAt = new Date(2026, 11, 22, 15, 48, 0).toISOString();
    const successorWithButtons = makeBotMessage({
      id: 'msg_succ_1',
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '复验提前做完了，通过。清单上没有剩下的事，整个流程周一就能上。\n\n周一上午十点发布，可以吗？',
      content: { quick_replies: ['可以，周一十点', '还是周三'] },
    });
    const ordinaryOutput = makeBotMessage({
      id: 'msg_plain_output',
      type: 'output',
      revision: undefined,
      text: '普通中间输出（非改写续行）',
    });

    // 1. Switch ON: successor draws mint bubble + live buttons; ordinary output stays grey.
    const onQuickReplyOn = vi.fn();
    const vSuccOn = renderRow(successorWithButtons, {
      lng: 'zh',
      reviseLatest: true,
      onQuickReply: onQuickReplyOn,
    });
    const succBubbleOn = vSuccOn.container.querySelector('[data-message-bubble]') as HTMLElement;
    expect(succBubbleOn).not.toBeNull();
    expect(succBubbleOn.className).toContain('bg-mint');
    expect(vSuccOn.container.querySelector('[data-head-stamp]')).toBeNull();
    expect(vSuccOn.container.querySelector('[data-since-line]')).toBeNull();
    fireEvent.click(vSuccOn.getByRole('button', { name: '可以，周一十点' }));
    expect(onQuickReplyOn).toHaveBeenCalledExactlyOnceWith('msg_succ_1', '可以，周一十点', null);
    vSuccOn.unmount();

    const vPlainOut = renderRow(ordinaryOutput, { lng: 'zh', reviseLatest: true });
    const plainBubble = vPlainOut.container.querySelector('[data-message-bubble]') as HTMLElement;
    expect(plainBubble).not.toBeNull();
    expect(plainBubble.className).not.toContain('bg-mint');
    expect(plainBubble.className).toContain('bg-foreground/[0.03]');
    vPlainOut.unmount();

    // 2. Switch OFF: successor STILL draws mint bubble + live buttons (and 2-arg callback parity).
    const onQuickReplyOff = vi.fn();
    const vSuccOff = renderRow(successorWithButtons, {
      lng: 'zh',
      reviseLatest: false,
      onQuickReply: onQuickReplyOff,
    });
    const succBubbleOff = vSuccOff.container.querySelector('[data-message-bubble]') as HTMLElement;
    expect(succBubbleOff).not.toBeNull();
    expect(succBubbleOff.className).toContain('bg-mint');
    fireEvent.click(vSuccOff.getByRole('button', { name: '还是周三' }));
    expect(onQuickReplyOff).toHaveBeenCalledExactlyOnceWith('msg_succ_1', '还是周三');
    vSuccOff.unmount();

    // 3. Withdrawn successor with switch ON -> head-only with 「hh:mm 撤回」, no bubble, no dash.
    const withdrawnSuccOn = makeBotMessage({
      id: 'msg_succ_withdrawn_on',
      type: 'output',
      revision: undefined,
      revision_successor: true,
      withdrawn: true,
      revised_at: revisedAt,
      text: '',
      content: {},
    });
    const vWithdrawnOn = renderRow(withdrawnSuccOn, { lng: 'zh', reviseLatest: true });
    expect(vWithdrawnOn.container.querySelector('[data-message-withdrawn]')).not.toBeNull();
    expect(vWithdrawnOn.container.querySelector('[data-message-bubble]')).toBeNull();
    expect(vWithdrawnOn.container.querySelector('[data-head-stamp]')?.textContent).toBe('15:48 撤回');
    expect(vWithdrawnOn.container.textContent).not.toContain('—');
    vWithdrawnOn.unmount();

    // 4. Withdrawn successor with switch OFF (no `withdrawn`, no `revised_at`, empty text & buttons) ->
    //    head-only with `chat.withdrawnStampNoTime` (no time, no dash).
    const withdrawnSuccOff = makeBotMessage({
      id: 'msg_succ_withdrawn_off',
      type: 'output',
      revision: undefined,
      revision_successor: true,
      withdrawn: undefined,
      revised_at: undefined,
      text: '',
      content: {},
    });
    const vWithdrawnOff = renderRow(withdrawnSuccOff, { lng: 'zh', reviseLatest: false });
    expect(vWithdrawnOff.container.querySelector('[data-message-withdrawn]')).not.toBeNull();
    expect(vWithdrawnOff.container.querySelector('[data-message-bubble]')).toBeNull();
    expect(vWithdrawnOff.container.querySelector('[data-head-stamp]')?.textContent).toBe('撤回');
    expect(vWithdrawnOff.container.textContent).not.toContain('—');
    vWithdrawnOff.unmount();

    // 5. Switch OFF: a successor with ONLY buttons or ONLY text is NOT empty / NOT withdrawn.
    const buttonsOnlySucc = makeBotMessage({
      id: 'msg_succ_btns_only',
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '',
      content: { quick_replies: ['可以，周一十点', '还是周三'] },
    });
    const vBtnsOnly = renderRow(buttonsOnlySucc, {
      lng: 'zh',
      reviseLatest: false,
      onQuickReply: vi.fn(),
    });
    expect(vBtnsOnly.container.querySelector('[data-message-withdrawn]')).toBeNull();
    expect(vBtnsOnly.getByRole('button', { name: '可以，周一十点' })).toBeTruthy();
    vBtnsOnly.unmount();

    const textOnlySucc = makeBotMessage({
      id: 'msg_succ_text_only',
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '复验提前做完了，通过。',
      content: {},
    });
    const vTextOnly = renderRow(textOnlySucc, { lng: 'zh', reviseLatest: false });
    expect(vTextOnly.container.querySelector('[data-message-withdrawn]')).toBeNull();
    expect(vTextOnly.container.querySelector('[data-message-bubble]')?.className).toContain('bg-mint');
    expect(vTextOnly.container.textContent).toContain('复验提前做完了，通过。');
    vTextOnly.unmount();

    const attachmentOnlySucc = makeBotMessage({
      id: 'msg_succ_att_only',
      type: 'output',
      revision: undefined,
      revision_successor: true,
      text: '',
      content: {
        attachments: [
          {
            token: 'att_1',
            url: '/api/media/att_1',
            name: 'release-checklist.pdf',
            mime: 'application/pdf',
            kind: 'file',
          },
        ],
      },
    });
    const vAttOnly = renderRow(attachmentOnlySucc, { lng: 'zh', reviseLatest: false });
    expect(vAttOnly.container.querySelector('[data-message-withdrawn]')).toBeNull();
    expect(vAttOnly.container.querySelector('[data-message-bubble]')?.className).toContain('bg-mint');
    expect(vAttOnly.container.textContent).toContain('release-checklist.pdf');
    vAttOnly.unmount();
  });

  it('suppresses since-line when answeredByLaterUser is true (even if already latched) while still observing and reporting shown revision', () => {
    vi.useFakeTimers();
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
    const msg = makeBotMessage({
      id: 'msg_answered_rev',
      revision: 3,
      revised_at: new Date(2026, 11, 23, 4, 13, 0).toISOString(),
      read_at: new Date(2026, 11, 23, 4, 12, 0).toISOString(),
      seen_revision: 1,
    });

    // Initially unanswered -> since-line renders and latches `true` in visit tracker.
    const view = renderRow(msg, {
      lng: 'zh',
      visitRevisions: visit,
      onRevisionShown,
      answeredByLaterUser: false,
    });
    expect(view.container.querySelector('[data-since-line]')?.textContent).toBe('你上次看过之后改写过');

    // User's reply arrives below it -> the latched news disappears immediately,
    // while the same sentinel goes on and reports the shown revision after 500 ms dwell.
    view.rerenderMessage(msg, {
      visitRevisions: visit,
      onRevisionShown,
      answeredByLaterUser: true,
    });
    expect(view.container.querySelector('[data-since-line]')).toBeNull();
    expect(observed).toHaveLength(1);
    expect(observed[0].target.hasAttribute('data-revision-end-sentinel')).toBe(true);

    act(() => {
      observed[0].callback(
        [{ isIntersecting: true, target: observed[0].target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
      vi.advanceTimersByTime(REVISION_SHOWN_DWELL_MS);
    });
    expect(onRevisionShown).toHaveBeenCalledExactlyOnceWith('msg_answered_rev', 3);
  });
});
