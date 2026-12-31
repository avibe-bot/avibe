/** @vitest-environment jsdom */
import { createRef, type ComponentProps, type MutableRefObject } from 'react';
import { cleanup, render, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { applyMessageUpdateById, fenceWindowAgainstHeld } from '../../lib/messageRevision';
import { mergeById } from '../../lib/transcriptOrder';
import { seenChats, useSeenChat } from '../../lib/seenChats';
import { normalizeSessionInfo } from '../../lib/sessionInfo';

vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
/** The dots on the partners' avatars. */
const dots = vi.hoisted(() => ({} as Record<string, string>));
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({
    botForSession: () => undefined, botForHandle: (handle: string) => (handle === 'ada' ? { handle, session_id: 'ses_ada' } : undefined),
    displayName: () => '', statusBySession: dots,
  }),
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
  id, scope_id: null, session_id: 'ses_seen', platform: 'avibe', author: 'user', type: 'user', source: 'user',
  author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null, text: `Words of ${id}`,
  content: {}, metadata: {}, created_at: at(second), updated_at: at(second), delivered_at: null, read_at: null, ...over,
});
const his = (id: string, second: number, seen?: number) => row(id, second, seen === undefined ? {} : { seen_at: at(seen) });
const its = (id: string, second: number) => row(id, second, { author: 'agent', type: 'result', source: 'agent' });

type TranscriptProps = ComponentProps<typeof Transcript>;

function open(messages: WorkbenchMessage[], over: Partial<TranscriptProps> = {}) {
  const followingTailRef = createRef<boolean>() as MutableRefObject<boolean>;
  followingTailRef.current = true;
  const props: TranscriptProps = {
    messages,
    session: {
      id: 'ses_seen', scope_id: null, project_id: null, title: 'Seen', agent_id: null, agent_name: 'vibey', agent_backend: 'vibey',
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
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );
  const view = render(page({}));
  return {
    session: props.session,
    show: (next: WorkbenchMessage[], more: Partial<TranscriptProps> = {}) => view.rerender(page({ messages: next, ...more })),
    signed: () => Array.from(view.container.querySelectorAll('[data-seen-sign]'), (each) => (
      each.closest('[data-message-id]')?.getAttribute('data-message-id'))),
    /** What travels: a copy of the sign, in the column itself. */
    travelling: () => view.container.querySelectorAll('[aria-hidden="true"].z-20').length,
  };
}

let animate: typeof Element.prototype.animate;
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('CSS', { escape: (value: string) => value });
  animate = Element.prototype.animate;
  Element.prototype.animate = vi.fn(() => ({
    finished: new Promise(() => undefined), cancel: vi.fn(), id: '', playState: 'running',
  })) as unknown as typeof Element.prototype.animate;
  Element.prototype.getAnimations = () => [];
  // jsdom lays nothing out: every element stands in the nearest positioned one above it.
  Object.defineProperty(HTMLElement.prototype, 'offsetParent', {
    configurable: true,
    get(this: HTMLElement) { return this.parentElement?.closest('.relative') ?? null; },
  });
});
afterEach(() => {
  cleanup();
  seenChats.clear();
  delete dots.ses_ada;
  vi.unstubAllGlobals();
  Element.prototype.animate = animate;
  Reflect.deleteProperty(Element.prototype, 'getAnimations');
  Reflect.deleteProperty(HTMLElement.prototype, 'offsetParent');
});

const waits = (id: string, second: number, since = second): WorkbenchMessage => ({ ...his(id, second, since), seen_waits: true });

describe('the eyes on the last message of his that the instance has', () => {
  it('stands on that message alone, moves on with the next one, and says so to a screen reader', () => {
    const page = open([his('one', 1)]);
    expect(page.signed()).toEqual([]);
    page.show([his('one', 1, 2)]);
    expect(page.signed()).toEqual(['one']);
    expect(document.querySelector('[data-seen-sign] [role="img"]')?.getAttribute('aria-label')).toBe('已送达');
    // The page still holds the older row as it was.
    page.show([his('one', 1, 2), his('two', 3)]);
    expect(page.signed()).toEqual(['one']);
    page.show([his('one', 1, 2), his('two', 3, 4)]);
    expect(page.signed()).toEqual(['two']);
  });

  it('becomes the face of the answer that comes', () => {
    const page = open([his('one', 1, 2)]);
    page.show([his('one', 1, 2), its('answer', 5)]);
    expect(page.signed()).toEqual([]);
    expect(page.travelling()).toBe(1);
  });

  it('goes there alone when his own emoji stands beside it, and not at all once the partner has put one in its place', () => {
    const [mine, its_] = [{ emoji: '👍', by: 'user' as const, mine: true }, { emoji: '👌', by: 'agent' as const }];
    const page = open([his('one', 1, 2)]);
    page.show([{ ...his('one', 1, 2), reactions: [mine] }]);
    page.show([{ ...his('one', 1, 2), reactions: [mine] }, its('answer', 5)]);
    expect(page.travelling()).toBe(1);
    expect(document.querySelectorAll('.z-20 [data-drawing]')).toHaveLength(1);
    expect(document.querySelectorAll('.z-20 [data-pupils]')).toHaveLength(1);
    cleanup();
    const other = open([his('one', 1, 2)]);
    other.show([{ ...his('one', 1, 2), reactions: [its_] }]);
    other.show([{ ...his('one', 1, 2), reactions: [its_] }, its('answer', 5)]);
    expect(other.travelling()).toBe(0);
  });

  it('MESSAGE-DELIVERY-347 comes to a message sent while the partner wrote an answer to an older one, though that answer stands below it', () => {
    const page = open([his('one', 1, 2), his('two', 3), its('answer to one', 5)]);
    expect(page.signed()).toEqual([]);
    page.show([his('one', 1, 2), his('two', 3, 6), its('answer to one', 5)]);
    expect(page.signed()).toEqual(['two']);
    page.show([his('one', 1, 2), his('two', 3, 6), its('answer to one', 5), its('answer to two', 9)]);
    expect(page.signed()).toEqual([]);
    expect(page.travelling()).toBe(1);
  });

  it('MESSAGE-DELIVERY-347 stands from the start on a message that waits, and no words of the partner take it before the message was taken in', () => {
    const page = open([his('one', 1, 2)]);
    page.show([his('one', 1, 2), waits('two', 3)]);
    expect(page.signed()).toEqual(['two']);
    page.show([his('one', 1, 2), waits('two', 3), its('answer to one', 5)], { working: true });
    expect([page.signed(), page.travelling()]).toEqual([['two'], 0]); // Nor does the working bubble.
    page.show([his('one', 1, 2), { ...his('two', 3, 6), seen_read: true }, its('answer to one', 5)], { working: true });
    expect([page.signed(), page.travelling()]).toEqual([['two'], 0]);
    page.show([his('one', 1, 2), { ...his('two', 3, 6), seen_read: true }, its('answer to one', 5), its('answer to two', 9)]);
    expect([page.signed(), page.travelling()]).toEqual([[], 1]);
  });

  it('blinks and goes when the Turn is over that it was put into, and not into words that were there before', () => {
    const page = open([waits('one', 1), its('words', 5)]);
    page.show([{ ...waits('one', 1), seen_over: true }, its('words', 5)]);
    expect([page.signed(), page.travelling()]).toEqual([[], 1]);
    const [ghost] = document.querySelectorAll<HTMLElement>('.z-20');
    expect(vi.mocked(ghost.animate).mock.contexts.filter((each) => each === ghost)).toHaveLength(1);
    expect(vi.mocked(ghost.animate).mock.calls.some(([frames]) => JSON.stringify(frames).includes('scale('))).toBe(false);
  });

  it('is on no message of the transcript while his last one waits outside it, and comes back when that is taken back', () => {
    const page = open([his('one', 1, 2)], { seenLater: at(4) });
    expect(page.signed()).toEqual([]);
    page.show([his('one', 1, 2)], { seenLater: null });
    expect(page.signed()).toEqual(['one']);
  });

  it('tells the row of its chat how it stands, once the messages are the instance’s own', () => {
    const listed = () => renderHook(() => useSeenChat('ses_seen')).result.current;
    const page = open([his('one', 1, 2)], { unreadHydrated: false, working: true });
    expect(listed()).toBe(false);
    page.show([his('one', 1, 2)], { unreadHydrated: true, working: true });
    expect(listed()).toBe(true);
    page.show([his('one', 1, 2)], { unreadHydrated: true, working: false }); // Taken in, and nobody is at it.
    expect(listed()).toBe(false);
    page.show([{ ...his('one', 1, 2), reactions: [{ emoji: '👌', by: 'agent' }] }], { unreadHydrated: true, working: true });
    expect(listed()).toBe(false);
    page.show([his('one', 1, 2), its('answer', 5)], { unreadHydrated: true, working: true, seenLater: new Date().toISOString() });
    expect(listed()).toBe(true);
    page.show([his('one', 1, 2), its('answer', 5)], { unreadHydrated: true, working: true, seenLater: null });
    expect(listed()).toBe(false);
    // A topic does not tell whether its partner works: that stands in the main chat, and on its avatar.
    for (const [dot, stands] of [[undefined, false], ['running', true], ['idle', false], ['failed', false]] as const) {
      if (dot) dots.ses_ada = dot;
      const topic = { ...page.session, visibility: 'topic' as const, partner: 'ada' };
      page.show([his('one', 1, 2)], { session: topic, unreadHydrated: true, working: false });
      expect([dot, listed()]).toEqual([dot, stands]);
    }
  });

  describe('its pupils', () => {
    /** When they go round, by the clock of the page: each element that turned, and how far into it. */
    let turned: { on: Element; from: number }[] = [];
    beforeEach(() => {
      turned = [];
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date', 'performance'] });
      vi.spyOn(Math, 'random').mockReturnValue(0);
      vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(18);
      Element.prototype.animate = function animated(this: Element, _: unknown, timing: KeyframeAnimationOptions) {
        if (this.matches('[data-pupils]')) turned.push({ on: this, from: -(timing.delay ?? 0) });
        return { finished: new Promise(() => undefined), cancel: vi.fn(), id: '', playState: 'running' } as unknown as Animation;
      } as typeof Element.prototype.animate;
    });
    afterEach(() => {
      vi.useRealTimers();
      vi.restoreAllMocks();
    });

    it('go round when any backend has taken it in, and again for as long as it is at it', () => {
      const page = open([waits('one', 1)], { working: true });
      vi.advanceTimersByTime(60_000);
      expect(turned).toHaveLength(0);
      page.show([his('one', 1, 2)], { working: true }); // As Claude Code, Codex and the others tell it: no `seen_read`.
      expect(turned).toHaveLength(1);
      vi.advanceTimersByTime(4300);
      expect(turned).toHaveLength(2);
      vi.advanceTimersByTime(60_000);
      expect(turned.length).toBeGreaterThan(12);
      const had = turned.length;
      page.show([his('one', 1, 2)], { working: false });
      vi.advanceTimersByTime(60_000);
      expect(turned).toHaveLength(had);
    });

    it('go round in a topic for as long as its partner has the dot of one at work', () => {
      const page = open([his('one', 1, 2)], { isLiveMessage: () => false });
      vi.advanceTimersByTime(60_000);
      expect(turned).toHaveLength(0);
      const topic = () => page.show([his('one', 1, 2)], { session: { ...page.session, visibility: 'topic', partner: 'ada' } });
      dots.ses_ada = 'running';
      topic();
      vi.advanceTimersByTime(3000);
      expect(turned).toHaveLength(1);
      dots.ses_ada = 'idle'; // As after a crash that took the Turn with it.
      topic();
      vi.advanceTimersByTime(60_000);
      expect(turned).toHaveLength(1);
    });

    it('finish the turn they are in on the way into the answer', () => {
      const page = open([waits('one', 1)], { working: true });
      page.show([his('one', 1, 2)], { working: true });
      vi.advanceTimersByTime(630);
      page.show([his('one', 1, 2), its('answer', 5)], { working: true });
      expect(turned).toHaveLength(2);
      expect([turned[1].on.closest('.z-20') !== null, turned[1].from]).toEqual([true, 500]);
      cleanup();
      const other = open([waits('one', 1)], { working: true });
      other.show([his('one', 1, 2)], { working: true });
      vi.advanceTimersByTime(2000);
      other.show([his('one', 1, 2), its('answer', 5)], { working: true });
      expect([other.travelling(), turned.length]).toEqual([1, 3]); // At rest: only the one it began with.
    });
  });

  it('stays under a failure notice, which is nobody’s face', () => {
    const page = open([his('one', 1, 2)]);
    page.show([his('one', 1, 2), row('failed', 5, { author: 'agent', type: 'notify', source: 'agent' })]);
    expect(page.signed()).toEqual(['one']);
  });

  it('slides into a working bubble that comes after it, and is back when that goes without an answer', () => {
    const page = open([his('one', 1, 2)]);
    page.show([his('one', 1, 2)], { working: true });
    expect(page.signed()).toEqual([]);
    expect(page.travelling()).toBe(1);
    page.show([his('one', 1, 2)], { working: false });
    expect(page.signed()).toEqual(['one']);
  });

  it('comes beside a working bubble that already stands, and stays there', () => {
    const page = open([his('one', 1)], { working: true });
    page.show([his('one', 1, 2)], { working: true });
    expect(page.signed()).toEqual(['one']);
    expect(page.travelling()).toBe(0);
  });

  it('blinks once and goes when the Turn ended and nothing came of the message', () => {
    const over = { ...his('one', 1, 2), seen_over: true };
    const page = open([his('one', 1, 2)]);
    page.show([over]);
    expect(page.signed()).toEqual([]);
    expect(page.travelling()).toBe(1);
    // The next one has the eyes again, whatever became of the one before.
    page.show([over, his('two', 3, 4)]);
    expect(page.signed()).toEqual(['two']);
  });

  it('goes the same way after a working bubble had taken it in', () => {
    const page = open([his('one', 1, 2)]);
    page.show([his('one', 1, 2)], { working: true });
    page.show([his('one', 1, 2)], { working: false });
    page.show([{ ...his('one', 1, 2), seen_over: true }], { working: false });
    expect(page.signed()).toEqual([]);
    expect(page.travelling()).toBe(1);
  });

  it('is not there when he comes back later, and nothing flies from it into words that come then', () => {
    const over = { ...his('one', 1, 2), seen_over: true };
    const page = open([over]);
    expect([page.signed(), page.travelling()]).toEqual([[], 0]);
    page.show([over, its('late', 9)]);
    expect([page.signed(), page.travelling()]).toEqual([[], 0]);
  });

  it('has no sign in a window of older messages, where the answer may be missing', () => {
    const page = open([his('one', 1, 2)], { needsLatestReload: true });
    expect(page.signed()).toEqual([]);
    page.show([his('one', 1, 2)], { needsLatestReload: false });
    expect(page.signed()).toEqual(['one']);
  });

  it('takes an answer of the very millisecond before for what it is, an answer to something else', () => {
    const sent = row('two', 3, { seen_at: '2026-12-26T12:00:05.123500Z' });
    const page = open([sent, { ...its('answer to one', 5), created_at: '2026-12-26T12:00:05.123100Z' }]);
    expect(page.signed()).toEqual(['two']);
  });

  it('leaves nothing travelling in the chat he goes on to', () => {
    const page = open([his('one', 1, 2)]);
    page.show([his('one', 1, 2), its('answer', 5)]);
    expect(page.travelling()).toBe(1);
    page.show([row('other', 1, { session_id: 'ses_other' })], { session: { ...page.session, id: 'ses_other' } });
    expect(page.travelling()).toBe(0);
  });

  it('moves nothing for what a read brings', () => {
    const page = open([his('one', 1, 2)], { isLiveMessage: () => false });
    page.show([his('one', 1, 2)], { isLiveMessage: () => false, working: true });
    expect(page.signed()).toEqual(['one']);
    // The answer and the end of its Turn, in one read.
    page.show([{ ...his('one', 1, 2), seen_over: true }, its('answer', 5)], { isLiveMessage: () => false });
    expect(page.signed()).toEqual([]);
    expect(page.travelling()).toBe(0);
  });

  it('is found by a read when the page missed the event', () => {
    expect(mergeById([his('one', 1)], [his('one', 1, 2)])[0].seen_at).toBe(at(2));
  });

  it.each<[string, (held: WorkbenchMessage[], next: WorkbenchMessage) => WorkbenchMessage[]]>([
    ['a read', (held, next) => mergeById(held, [next])],
    ['an event', (held, next) => applyMessageUpdateById(held, next)],
    ['a window swapped in', (held, next) => fenceWindowAgainstHeld(held, [next])],
  ])('keeps of two copies the later one, whatever brings the other (%s): over stays over, until it goes out anew', (_, land) => {
    const over = { ...his('one', 1, 2), seen_over: true };
    const state = (first: WorkbenchMessage, ...copies: WorkbenchMessage[]) => copies.reduce(land, [first])[0];
    expect(state(his('one', 1, 2), over)).toMatchObject({ seen_at: at(2), seen_over: true });
    expect(state(over, his('one', 1, 2))).toMatchObject({ seen_at: at(2), seen_over: true });
    expect(state(over, his('one', 1))).toMatchObject({ seen_at: at(2), seen_over: true });
    expect(state(over, his('one', 1, 7)).seen_over).toBeUndefined();
    expect(state(his('one', 1, 7), over)).toMatchObject({ seen_at: at(7) });
    // From waiting to read, whichever copy comes last, and also within one moment.
    const read = { ...his('one', 1, 2), seen_read: true };
    for (const copy of [state(waits('one', 1), read), state(read, waits('one', 1)), state(waits('one', 1, 2), read), state(read, waits('one', 1, 2))]) {
      expect([copy.seen_at, copy.seen_waits, copy.seen_read]).toEqual([at(2), undefined, true]);
    }
  });
});
