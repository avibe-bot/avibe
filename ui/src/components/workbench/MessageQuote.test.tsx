/** @vitest-environment jsdom */
import { createRef, type ComponentProps, type MutableRefObject } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, useLocation } from 'react-router-dom';

import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { atHand } from '../../lib/atHand';
import { applyMessageUpdateById, fenceWindowAgainstHeld } from '../../lib/messageRevision';
import { AT_HAND } from '../../lib/reactionEmojis';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { placed } from '../../lib/passages';
import { mergeById } from '../../lib/transcriptOrder';

vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({ botForSession: () => undefined, displayName: () => '' }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../lib/useIsDesktop', () => ({ isDesktopViewport: () => false, useIsDesktop: () => false }));

import { Transcript } from './ChatTranscript';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', fallbackLng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false },
});

const at = (second: number) => `2026-12-26T12:00:${String(second).padStart(2, '0')}Z`;
const row = (id: string, second: number, over: Partial<WorkbenchMessage>): WorkbenchMessage => ({
  id, scope_id: null, session_id: 'ses_quote', platform: 'avibe', author: 'user', type: 'user', source: 'user',
  author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null, text: `Words of ${id}`,
  content: {}, metadata: {}, created_at: at(second), updated_at: at(second), delivered_at: null, read_at: null, ...over,
});
const his = (id: string, second: number) => row(id, second, {});
const its = (id: string, second: number, answers?: string, over: object = {}) => row(id, second, {
  author: 'agent', type: 'result', source: 'agent',
  ...(answers ? { quote: { message_id: answers, number: 7, author: 'user', author_name: null, at: at(1), state: 'ok', text: `Words of ${answers}`, answers: true, ...over } } : {}),
});

function Path() {
  const { pathname, search } = useLocation();
  return <i data-testid="path">{pathname + search}</i>;
}

type TranscriptProps = ComponentProps<typeof Transcript>;

function open(messages: WorkbenchMessage[], over: Partial<TranscriptProps> = {}) {
  const followingTailRef = createRef<boolean>() as MutableRefObject<boolean>;
  followingTailRef.current = true;
  const props: TranscriptProps = {
    messages,
    session: {
      id: 'ses_quote', scope_id: null, project_id: null, title: 'Quote', agent_id: null, agent_name: 'vibey', agent_backend: 'vibey',
      agent_variant: null, model: null, reasoning_effort: null, status: 'active', pinned: false, agent_status: 'idle', workdir: null,
      native_session_id: null, created_at: at(0), updated_at: at(0), last_active_at: at(0), metadata: {},
    } as WorkbenchSession,
    agentDisplayName: 'Vibey', working: false, hasOlder: false, loadingOlder: false, historyGap: false,
    onLoadOlder: vi.fn().mockResolvedValue(true), needsLatestReload: false, onReloadLatest: vi.fn().mockResolvedValue(true),
    jumpTarget: null, onJumpHandled: vi.fn(), highlightedId: null, messageFontSize: 13, onQuickReply: vi.fn(),
    onFailureRetry: vi.fn(), onQuotaContinuationSettled: vi.fn(), provisionRequestsByMessage: new Map(),
    onVaultRequestResolved: vi.fn(), onQuoteSelection: vi.fn(), onAskInNewSession: vi.fn(), readOnly: false, followingTailRef, ...over,
  };
  const page = (next: Partial<TranscriptProps>) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
            <Transcript {...props} {...next} />
            <Path />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );
  const view = render(page({}));
  return {
    session: props.session,
    show: (next: WorkbenchMessage[], more: Partial<TranscriptProps> = {}) => view.rerender(page({ messages: next, ...more })),
    /** The bubbles that show what they answer. */
    quoting: () => Array.from(view.container.querySelectorAll('[data-message-quote]'), (each) => (
      each.closest('[data-message-id]')?.getAttribute('data-message-id'))),
  };
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('CSS', { escape: (value: string) => value });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('what a message answers', () => {
  it('stands on an answer only when something is between the two', () => {
    const page = open([his('one', 1), its('right below', 2, 'one'), his('two', 3), its('late', 4, 'one'), its('free', 5)]);
    expect(page.quoting()).toEqual(['late']);
    expect(document.querySelector('[data-message-quote]')?.textContent).toBe('Words of one');
  });

  it('always stands where somebody chose it', () => {
    const page = open([his('one', 1), its('right below', 2, 'one', { answers: undefined })]);
    expect(page.quoting()).toEqual(['right below']);
  });

  it('shows a name where the words mention somebody', () => {
    open([his('one', 1), its('below', 2, 'one', { answers: undefined, text: 'Ask @<bot:main> first', shown: 'Ask @Vibey first' })]);
    expect(document.querySelector('[data-message-quote]')?.textContent).toBe('Ask @Vibey first');
  });

  it('shows none for an answer directly below its question, though a hidden row lies between the two', () => {
    const hidden = row('task', 2, { author: 'harness', type: 'harness', source: 'harness' });
    const rows = [his('one', 1), hidden, its('answer', 3, 'one')];
    expect(open(rows, { showHarnessMessages: false }).quoting()).toEqual([]);
    cleanup();
    expect(open(rows, { showHarnessMessages: true }).quoting()).toEqual(['answer']);
  });

  it('keeps the quote of the first loaded message when the page above it lands, so that nothing moves', () => {
    const answer = its('answer', 2, 'one');
    const page = open([answer], { hasOlder: true });
    expect(page.quoting()).toEqual(['answer']);
    page.show([his('one', 1), answer], { hasOlder: false });
    expect(page.quoting()).toEqual(['answer']);
  });

  /** A tap on the quote, and the jump as the page makes it: under way, then landed. */
  const jump = (page: ReturnType<typeof open>, rows: WorkbenchMessage[]) => {
    fireEvent.click(document.querySelector('[data-message-quote]')!);
    page.show(rows, { jumpTarget: 'one' });
    page.show(rows, { jumpTarget: null });
  };
  const wayBack = () => screen.queryByRole('button', { name: '回到刚才' });
  const far = () => [his('one', 1), his('two', 2), its('late', 3, 'one')];

  it('leads to the message, and one button leads back once', () => {
    const goTo = vi.fn();
    const page = open(far(), { onGoToMessage: goTo });
    jump(page, far());
    expect(goTo).toHaveBeenLastCalledWith('one');
    fireEvent.click(wayBack()!);
    expect(goTo).toHaveBeenLastCalledWith('late');
    expect(wayBack()).toBeNull();
  });

  it('offers no way back before the jump has landed, nor when the answer is still in sight', () => {
    const page = open(far(), { onGoToMessage: vi.fn() });
    fireEvent.click(document.querySelector('[data-message-quote]')!);
    expect(wayBack()).toBeNull(); // A message that is gone is never reached.
    const box = { top: 0, left: 0, right: 100, bottom: 100, width: 100, height: 100, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    const sight = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(box);
    jump(page, far());
    expect(wayBack()).toBeNull();
    sight.mockRestore();
  });

  it('forgets the way back when he sends something or goes to the latest message', () => {
    const page = open(far(), { onGoToMessage: vi.fn() });
    jump(page, far());
    expect(wayBack()).not.toBeNull();
    page.show(far(), { sentRowFollow: 1 });
    expect(wayBack()).toBeNull();
    jump(page, far());
    page.show(far(), { needsLatestReload: true }); // The window around a far message.
    expect(wayBack()).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '回到最新' }));
    expect(wayBack()).toBeNull();
  });

  it('says that the message was taken back, and leads nowhere', () => {
    const goTo = vi.fn();
    open([his('one', 1), his('two', 2), its('late', 3, 'one', { state: 'withdrawn', text: undefined })], { onGoToMessage: goTo });
    const quote = document.querySelector<HTMLButtonElement>('[data-message-quote]')!;
    expect(quote.textContent).toBe('已撤回');
    fireEvent.click(quote);
    expect(goTo).not.toHaveBeenCalled();
  });

  it('hides words that are taken back while the page is open, whether their own row is loaded or not', () => {
    const taken = row('one', 1, { withdrawn: true, text: '' });
    const answer = its('late', 3, 'one');
    for (const rows of [[his('one', 1), his('two', 2), answer], [his('two', 2), answer]]) {
      const quote = applyMessageUpdateById(rows, taken).find((each) => each.id === 'late')?.quote;
      expect(quote).toMatchObject({ message_id: 'one', state: 'withdrawn' });
      expect(quote?.text).toBeUndefined();
    }
    // An older frame of the same message, landing late, takes nothing back.
    const current = [row('one', 1, { revision: 3 }), his('two', 2), answer];
    expect(applyMessageUpdateById(current, { ...taken, revision: 2 })).toBe(current);
  });

  it('learns it from the next read when the page missed the event, also that the message left the chat', () => {
    const answer = its('late', 3, 'one');
    expect(mergeById([answer], [its('late', 3, 'one', { state: 'withdrawn', text: undefined })])[0].quote?.state).toBe('withdrawn');
    expect(mergeById([answer], [its('late', 3)])[0].quote).toBeUndefined();
  });

  it.each([undefined, 1])('does not bring words back that were taken, by whichever road an older copy lands (revision %s)', (revision) => {
    const answer = { ...its('late', 3, 'one'), ...(revision ? { revision } : {}) };
    const [held] = applyMessageUpdateById([answer], row('one', 1, { withdrawn: true, text: '' }));
    const newer = { ...answer, ...(revision ? { revision: revision + 1 } : {}) };
    for (const [road, after] of [
      ['a read', mergeById([held], [answer])],
      ['a read of a newer wording', mergeById([held], [newer])],
      ['an event', applyMessageUpdateById([held], newer)],
      ['a window swapped in', fenceWindowAgainstHeld([held], [newer])],
    ] as const) {
      expect([road, after[0].quote?.state, after[0].quote?.text]).toEqual([road, 'withdrawn', undefined]);
    }
  });
});

describe('words of his in an answer', () => {
  const answer = (text: string, sentences: object[]) => row('late', 3, {
    author: 'agent', type: 'result', source: 'agent', text,
    quote: { message_id: 'two', number: 7, author: 'user', author_name: null, at: at(2), state: 'ok', text: 'Words of two', answers: true, sentences } as WorkbenchMessage['quote'],
  });
  const TEXT = '> Words of one\nThe first.\n\n> Words of two\nThe second.\n\n> Words of nobody\nruns on';
  const FOUND = [
    { line: 0, lines: 1, text: 'Words of one', message_id: 'one' },
    { line: 3, lines: 1, text: 'Words of two', message_id: 'two' },
  ];
  const quotes = () => Array.from(document.querySelectorAll<HTMLElement>('[data-message-quote]'));

  it('are quoted where they stand, each leading to its own message, and nothing is said twice at the top', () => {
    const goTo = vi.fn();
    open([his('one', 1), his('two', 2), row('between', 3, {}), answer(TEXT, FOUND)], { onGoToMessage: goTo });
    expect(quotes().map((each) => each.textContent?.trim())).toEqual(['Words of one', 'Words of two']);
    // The answer below a quote is not a part of it. A quote of something else is ordinary Markdown.
    expect(Array.from(document.querySelectorAll('blockquote:not([data-message-quote])'), (each) => each.textContent?.trim())).toEqual(['Words of nobody\nruns on']);
    expect(screen.getByText('The first.').closest('blockquote')).toBeNull();
    fireEvent.click(quotes()[0]);
    fireEvent.keyDown(quotes()[1], { key: 'Enter' });
    expect(goTo.mock.calls).toEqual([['one'], ['two']]);
  });

  it('leave a link in them its own tap', () => {
    const goTo = vi.fn();
    open([his('one', 1), answer('> See [the page](https://example.com)\nYes.', [{ line: 0, lines: 1, text: 'See the page', message_id: 'one' }])], { onGoToMessage: goTo });
    fireEvent.click(screen.getByText('the page'));
    expect(goTo).not.toHaveBeenCalled();
    fireEvent.click(quotes()[0]);
    expect(goTo).toHaveBeenCalledWith('one');
  });

  it('light up once in the message they lead to', () => {
    vi.useFakeTimers();
    const lit: string[] = [];
    Object.assign(Range.prototype, {
      getClientRects(this: Range) {
        lit.push(this.toString());
        return [];
      },
    });
    const rows = [his('one', 1), his('two', 2), answer(TEXT, FOUND)];
    const page = open(rows, { onGoToMessage: vi.fn() });
    fireEvent.click(quotes()[0]);
    page.show(rows, { jumpTarget: 'one' });
    page.show(rows, { jumpTarget: null });
    act(() => vi.advanceTimersByTime(1_000));
    page.show(rows, { jumpTarget: 'one' });
    page.show(rows, { jumpTarget: null });
    act(() => vi.advanceTimersByTime(1_000));
    expect(lit).toEqual(['Words of one']);
    Reflect.deleteProperty(Range.prototype, 'getClientRects');
    vi.useRealTimers();
  });
});

describe('words he quoted within his own text', () => {
  const quoting = (text: string, found: [string, string][]) => ({
    ...his('mine', 3), text, passages: placed(text, found.map(([message_id, words]) => ({ message_id, text: words }))),
  });
  const drawn = () => Array.from(document.querySelectorAll<HTMLElement>('[data-passage]'));

  it('lead each to their message, with his text around them unchanged', () => {
    const goTo = vi.fn();
    const quote = vi.fn();
    const text = 'Is 「two」 like **this** 「Words of one」, or 「typed」?';
    open([his('one', 1), its('two', 2), quoting(text, [['one', 'Words of one'], ['two', 'two']])], { onGoToMessage: goTo, onQuoteMessage: quote, onReact: vi.fn() });
    expect(document.querySelector('[data-own-bubble] .vr-markdown')?.textContent).not.toBeNull();
    expect(drawn().map((each) => each.textContent)).toEqual(['「two」', '「Words of one」']);
    expect(drawn()[0].closest('.vr-markdown')!.textContent).toBe(text.replace(/\*/g, ''));
    fireEvent.click(drawn()[1]);
    fireEvent.keyDown(drawn()[0], { key: 'Enter' });
    expect(goTo.mock.calls).toEqual([['one'], ['two']]);
    expect(document.querySelector('[data-message-bar]')).toBeNull(); // The bubble keeps still.
  });

  it('are found over several lines, among marks he wrote himself and names', () => {
    const text = '「my own」\n\n“a | b\nc 『d』”\n「Ask @<bot:main>」';
    open([his('one', 1), quoting(text, [['one', 'a | b\nc 『d』'], ['one', 'Ask @<bot:main>']])], { onGoToMessage: vi.fn() });
    expect(drawn().map((each) => each.textContent).join('')).toMatch(/^“a \| b\n?c 『d』”「Ask/);
    expect(drawn().filter((each) => each.tabIndex === 0)).toHaveLength(2);
  });

  it('stay plain text where the marks cannot be told for certain', () => {
    open([his('one', 1), quoting('「one」 <!-- 「 -->', [['one', 'one']])], { onGoToMessage: vi.fn() });
    expect(drawn()).toEqual([]);
    expect(document.querySelector('[data-message-id="mine"]')?.textContent).toContain('「one」');
  });
});

describe('a tap on a bubble', () => {
  const bar = () => document.querySelector('[data-message-bar]');
  const bubble = (id: string) => document.querySelector(`[data-message-id="${id}"] :is([data-message-bubble], [data-own-bubble])`)!;
  const link = () => its('link', 3, undefined, {});
  const tap = (target: Element) => {
    fireEvent.pointerDown(target);
    fireEvent.click(target);
  };

  it('brings the bar, and a second one takes it away', () => {
    const quote = vi.fn();
    open([his('one', 1), its('two', 2)], { onQuoteMessage: quote, onReact: vi.fn() });
    tap(bubble('one'));
    expect(bar()?.querySelectorAll('button')).toHaveLength(9);
    expect(bar()?.textContent).toContain('引用复制收藏');
    tap(bubble('one'));
    expect(bar()).toBeNull();
    tap(bubble('two'));
    fireEvent.click(screen.getByRole('button', { name: '引用' }));
    expect(quote.mock.calls.map(([message]) => message.id)).toEqual(['two']);
    expect(bar()).toBeNull();
  });

  it('offers the emojis he uses, in the next bar that opens', () => {
    open([his('one', 1)], { onQuoteMessage: vi.fn(), onReact: vi.fn() });
    const row = () => Array.from(bar()!.querySelectorAll('button')).slice(0, 5).map((each) => each.getAttribute('aria-label'));
    tap(bubble('one'));
    act(() => atHand.take(['🔥', '👏', '👍', '❤️', '😂'], 1));
    expect(row()).toEqual([...AT_HAND]);
    fireEvent.keyDown(document, { key: 'Escape' });
    tap(bubble('one'));
    expect(row()).toEqual(['🔥', '👏', '👍', '❤️', '😂']);
    atHand.clear();
  });

  it('leaves links, buttons and selected words their own', () => {
    open([his('one', 1), { ...link(), text: 'See [the page](https://example.com) now' }], { onQuoteMessage: vi.fn(), onReact: vi.fn() });
    tap(screen.getByText('the page'));
    expect(bar()).toBeNull();
    window.getSelection()!.selectAllChildren(bubble('one'));
    tap(bubble('one'));
    expect(bar()).toBeNull();
    window.getSelection()!.removeAllRanges();
    tap(bubble('one'));
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(bar()).toBeNull();
  });

  it('offers only Copy and Save where he may only read, and nothing on what cannot be quoted yet', () => {
    open([his('one', 1)], { onQuoteMessage: vi.fn(), onReact: vi.fn(), readOnly: true });
    tap(bubble('one'));
    expect(bar()?.textContent).toBe('复制收藏');
    expect(bar()?.querySelector('[data-bar-todo]')).toBeNull();
    expect(bar()?.querySelector('[data-bar-keep]')).toBeTruthy();
    cleanup();
    open([{ ...his('one', 1), delivery_pending: true }], { onQuoteMessage: vi.fn(), onReact: vi.fn() });
    tap(bubble('one'));
    expect(bar()).toBeNull();
  });

  it('shows a letter by who wrote it and its title, and a tap opens it where letters are read', () => {
    const letter = {
      id: 'L1', at: at(1), mine: false, box: 'letters', who: { kind: 'friend', id: 'f1', name: '小王', address: 'wang@harbor' }, partner: { bot: 'release', name: '发布' },
      title: '周五的验收', first: '还差两项', files: 0, read: false, state: null, reason: null, uncertain: false,
    };
    const quoting = (id: string, more: object) => row(id, 2, { quote: { message_id: 'letter:L1', number: null, author: 'letter', author_name: null, at: at(1), state: 'ok', kind: 'letter', ...more } });
    const goTo = vi.fn();
    // What a partner on another Avibe of his is called there is its own claim: the address stands instead.
    const own = { ...letter, who: { ...letter.who, own: true } };
    open([quoting('m1', { letter }), quoting('m4', { letter: own }), quoting('m2', {}), quoting('m3', { state: 'withdrawn' })], { onGoToMessage: goTo });
    const shown = [...document.querySelectorAll<HTMLButtonElement>('[data-message-quote]')];
    expect(shown.map((each) => [each.textContent, each.disabled])).toEqual([['小王 · 周五的验收', false], ['wang@harbor · 周五的验收', false], ['一封信', true], ['信已经不在了', true]]);
    fireEvent.click(shown[0]);
    expect(goTo).not.toHaveBeenCalled();
    expect(screen.getByTestId('path').textContent).toBe('/contacts?view=mail&of=f1&by=release&read=L1');
  });
});
