/* @vitest-environment jsdom */
// 「邮件」: which list the page asks for, what a tap opens, and where Back leads. The views have tests of their own.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate, type InitialEntry } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { ToastProvider } from '@/context/ToastProvider';
import i18n from '@/i18n';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
const desktop = vi.hoisted(() => ({ is: false }));
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));
vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => desktop.is }));

import { sessionDraftQuotes } from '@/lib/sessionDraftQuotes';

import { ContactsPage } from './ContactsPage';
import { mailPath, readMailSelection } from './mailRoute';

const RELEASE = {
  handle: 'release', display_name: '发布负责人', avatar: { kind: 'emoji', emoji: '🚀', hue: 262 }, role: '', agent_name: 'release',
  session_id: 'ses_release', builtin: false, hide_details: true, line: '', line_set_at: null,
} as unknown as Bot;

const LETTER = { kind: 'friend', id: 'f1', name: '小王', address: 'wang@harbor', proven: true, known: null };
/** A thread of one letter, as a row of the list. */
const row = (id: string, more: { who?: object; mine?: boolean; state?: string; delivery?: object; [key: string]: unknown } = {}) => {
  const { who, mine = false, state: sent, delivery, ...rest } = more;
  return {
    id, subject: `title ${id}`, partner: { bot: 'release', name: '发布负责人', address: 'release@studio' }, box: 'all', reason: null, deleteOn: null, unread: false,
    people: [{ ...LETTER, ...who }], about: mine ? null : { ...LETTER, ...who }, ours: mine, count: 1, files: false, asks: null,
    newest: { id, at: '2026-12-26T01:00:00Z', mine, text: `first words of ${id}`, ...(sent ? { state: sent } : {}), ...(delivery ? { delivery } : {}) }, ...rest,
  };
};
const STRANGER = { kind: 'stranger', id: null, name: null, address: 'li@acme' };
const BULK = { kind: 'address', id: null, name: null, address: 'x@bulk.example', proven: false };
const friend = {
  id: 'f1', avibe: 'harbor', address: 'wang@harbor', name: '小王', named: true, remark: null, since: '2026-12-01T00:00:00Z', state: 'friend',
  added_by: { kind: 'owner', bot: null }, key_changed: null, same_owner: false, last: '2026-12-26T01:00:00Z',
  with: [{ bot: 'release', name: '发布负责人', letters: 2, last: '2026-12-26T01:00:00Z' }],
};
const drafts = { getSessionDraft: vi.fn(), getCachedSessionDraft: vi.fn(), setSessionDraft: vi.fn() };
const state = { pages: {} as Record<string, object>, asked: [] as string[], strangers: true, blocked: [] as object[], threads: {} as Record<string, object>, seen: [] as string[], acts: [] as string[], refuse: [] as (Response | Promise<Response>)[], contacts: null as Promise<Response> | null };
const answer = (body: object, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function serve(path: string, init?: RequestInit): Response | Promise<Response> {
  const [route, query = ''] = path.split('?');
  const get = new URLSearchParams(query);
  if (route === '/api/mail/threads') {
    state.asked.push(query);
    return answer({ threads: [], more: false, tabs: { strangers: state.strangers }, ...state.pages[query] });
  }
  if (route === '/api/mail/threads/thread') {
    const id = get.get('id')!;
    const listed = Object.values(state.pages).flatMap((page) => (page as { threads?: ReturnType<typeof row>[] }).threads ?? []).find((item) => item.id === id) ?? row(id);
    const { people: [who], newest } = listed;
    return state.threads[id] ? answer(state.threads[id]) : answer({
      ...listed, letters: [{ ...newest, who, text: `whole text of ${id}`, files: [], later: [], missing: [], more_missing: 0, cut: false }],
      earlier: null, last: newest.mine ? null : id, blockable: listed.box === 'strangers',
    });
  }
  if (route === '/api/mail/threads/seen') {
    state.seen.push(JSON.parse(String(init?.body)).id);
    return answer({ ok: true });
  }
  if (route === '/api/mail/friends') return state.contacts ?? answer({ cannot_check: false, friends: [friend], proposals: [], sent: [], blocked: state.blocked });
  if (route === '/api/mail/friends/add') {
    const body = JSON.parse(String(init?.body || '{}')) as { address?: string };
    return answer({
      ok: true,
      friend: {
        ...friend,
        id: 'f_added',
        address: body.address ?? STRANGER.address,
        name: null,
        named: false,
      },
    });
  }
  if (route === '/api/mail/friends/block' || route === '/api/mail/friends/report') {
    const name = route.split('/').pop()!;
    state.acts.push(`${name} ${JSON.parse(String(init?.body)).id}`);
    return state.refuse.shift() ?? answer(name === 'report' ? { reported: true } : {});
  }
  if (route === '/api/mail/friends/count') return answer({ waiting: 0 });
  if (route === '/api/mail/strangers') return state.strangers ? answer({ count: 1, senders: [] }) : answer({ available: false, reason: 'not_offered' });
  if (route === '/api/mail/quiet') return answer({ count: 0, senders: [] });
  if (route === '/api/mail/mailboxes') return answer({ available: true, avibe: 'studio', bots: [], registering: false });
  return answer({ error: 'changed' }, 409);
}

function Where() {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return <button type="button" data-testid="where" onClick={() => navigate(-1)}>{pathname + search}</button>;
}
const where = () => screen.getByTestId('where').textContent;
const systemBack = () => fireEvent.click(screen.getByTestId('where'));
const element = (selector: string) =>
  waitFor(() => {
    const found = document.querySelector<HTMLElement>(selector);
    if (!found) throw new Error(`no ${selector}`);
    return found;
  });
const threadRow = (id: string) => element(`[data-thread="${id}"]`);

function open(entry: InitialEntry | InitialEntry[]) {
  const entries = Array.isArray(entry) ? entry : [entry];
  const api = {
    getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 0, problem: 0 } }),
    getBotCard: vi.fn().mockRejectedValue(new Error('off')), connectWorkbenchEvents: vi.fn(() => () => {}), ...drafts,
  } as unknown as ApiContextType;
  const bots = {
    bots: [RELEASE], loaded: true, listed: true, rosterReadOrder: 1, limit: { count: 1, max: 10 }, mainUnavailable: null,
    botForHandle: (h: string) => (h === 'release' ? RELEASE : undefined), botForSession: () => undefined,
    displayName: (b: Bot) => b.display_name, holdOrder: () => () => {}, refresh: vi.fn().mockResolvedValue(undefined),
  } as unknown as BotsState;
  return render(
    <MemoryRouter initialEntries={entries} initialIndex={entries.length - 1}>
      <RouteSurfaceActiveContext.Provider value>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
            <BotsContext.Provider value={bots}>
              <ToastProvider>
                <Routes><Route path="/contacts/:handle?" element={<ContactsPage />} /><Route path="*" element={null} /></Routes>
              </ToastProvider>
              <Where />
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  Object.assign(state, { pages: {}, asked: [], strangers: true, blocked: [], threads: {}, seen: [], acts: [], refuse: [], contacts: null });
  desktop.is = false;
  vi.spyOn(document, 'hasFocus').mockReturnValue(true);
  sight = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({ top: 10, bottom: 90, height: 80 } as DOMRect);
  apiFetchMock.mockImplementation(async (path, init) => serve(path, init));
  await i18n.changeLanguage('zh');
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); vi.restoreAllMocks(); });
let sight: ReturnType<typeof vi.spyOn<Element, 'getBoundingClientRect'>>;

describe('「邮件」 in 通讯录', () => {
  it('is reached by one door, and every kind of letter opens where it belongs', async () => {
    state.pages['box=all'] = {
      threads: [row('a', { unread: true }), row('s', { box: 'strangers', reason: 'avibe', who: STRANGER })], more: false,
    };
    state.pages['box=junk'] = { threads: [row('j', { box: 'junk', reason: 'scam', who: BULK })], more: false };
    open('/contacts');
    fireEvent.click(await element('[data-contacts-door="mail"]'));
    expect(screen.queryByText('陌生人的来信')).toBeNull();
    fireEvent.click(await threadRow('a'));
    expect(await screen.findByText('whole text of a')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&open=a');
    // He has it before him: it is not new any more. And only what he has opened.
    await waitFor(() => expect(state.seen).toEqual(['a']));
    systemBack();
    fireEvent.click(await threadRow('s'));
    expect(await screen.findByText('whole text of s')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&open=s');
    systemBack();
    await waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-thread="s"]')));
    fireEvent.click(document.querySelector('[data-mail-tab="junk"]')!);
    fireEvent.click(await threadRow('j'));
    expect(await screen.findByText('whole text of j')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&tab=junk&open=j');
    systemBack();
    expect(where()).toBe('/contacts?view=mail&tab=junk');
    systemBack();
    expect(where()).toBe('/contacts');
  });

  it('does not take a letter for seen that comes while the thread lies open and nobody is there', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const focus = vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    const letter = (id: string) => ({ ...row(id).newest, who: LETTER, text: `whole text of ${id}`, files: [], later: [], missing: [], more_missing: 0, cut: false });
    const thread = (last: string, ...ids: string[]) => ({ ...row('a', { unread: true }), letters: ids.map(letter), earlier: null, last, blockable: false });
    state.pages['box=all'] = { threads: [row('a', { unread: true })], more: false };
    state.threads.a = thread('a', 'a');
    open('/contacts?view=mail&open=a');
    await waitFor(() => expect(state.seen).toEqual(['a']));
    state.threads.a = thread('b', 'a', 'b');
    await vi.advanceTimersByTimeAsync(15_000);
    await screen.findByText('whole text of b');
    await vi.advanceTimersByTimeAsync(30_000);
    expect(state.seen).toEqual(['a']);
    // Another window has the focus: a mouse that goes across this one says nothing.
    focus.mockReturnValue(false);
    fireEvent.pointerMove(window);
    expect(state.seen).toEqual(['a']);
    focus.mockReturnValue(true);
    fireEvent.pointerMove(window);
    await waitFor(() => expect(state.seen).toEqual(['a', 'b']));
  });

  it('does not take the first new letter for seen in a thread that had nothing new when he opened it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const letter = (id: string) => ({ ...row(id).newest, who: LETTER, text: `whole text of ${id}`, files: [], later: [], missing: [], more_missing: 0, cut: false });
    const thread = (unread: boolean, last: string, ...ids: string[]) => ({ ...row('a', { unread }), letters: ids.map(letter), earlier: null, last, blockable: false });
    state.pages['box=all'] = { threads: [row('a')], more: false };
    state.threads.a = thread(false, 'a', 'a');
    open('/contacts?view=mail&open=a');
    await screen.findByText('whole text of a');
    state.threads.a = thread(true, 'b', 'a', 'b');
    await vi.advanceTimersByTimeAsync(15_000);
    await screen.findByText('whole text of b');
    await vi.advanceTimersByTimeAsync(30_000);
    expect(state.seen).toEqual([]);
    // He is back, but the letter is folded away or above the screen: then he has not seen it either.
    sight.mockReturnValue({ top: 0, bottom: 0, height: 0 } as DOMRect);
    fireEvent.pointerMove(window);
    expect(state.seen).toEqual([]);
    sight.mockReturnValue({ top: 10, bottom: 90, height: 80 } as DOMRect);
    fireEvent.pointerMove(window);
    await waitFor(() => expect(state.seen).toEqual(['b']));
  });

  it('shows the letter a quote names, also in the folded middle and far up in a long thread', async () => {
    const letter = (n: number) => ({ ...row(`l${n}`).newest, id: `l${n}`, who: LETTER, text: `whole text of l${n}`, files: [], later: [], missing: [], more_missing: 0, cut: false });
    const part = (from: number, to: number, earlier: string | null) => ({ ...row('l0', { count: 30 }), letters: Array.from({ length: to - from }, (_, n) => letter(from + n)), earlier, last: 'l29', blockable: false });
    apiFetchMock.mockImplementation(async (path, init) =>
      path.startsWith('/api/mail/threads/thread') ? answer(path.includes('before=l10') ? part(0, 10, null) : path.includes('before=l20') ? part(10, 20, 'l10') : part(20, 30, 'l20')) : serve(path, init));
    const view = open('/contacts?view=mail&open=l24');
    await screen.findByText('whole text of l24');
    view.unmount();
    open('/contacts?view=mail&open=l12');
    await screen.findByText('whole text of l12');
    cleanup();
    // The list names a thread by its oldest letter. For that nothing more is read than the newest ones.
    open('/contacts?view=mail&open=l0');
    await screen.findByText('whole text of l29');
    expect(document.querySelector('[data-letter="l12"]')).toBeNull();
    expect(document.querySelector('[data-thread-earlier]')).toBeTruthy();
  });

  it('says why there are no letters here, also where a thread was open', async () => {
    apiFetchMock.mockImplementation(async (path, init) => (path.startsWith('/api/mail/threads') ? answer({ available: false, reason: 'not_paired' }) : serve(path, init)));
    open('/contacts?view=mail&open=a');
    const pane = await element('[data-mail-thread-pane]');
    await waitFor(() => expect(pane.textContent).toContain(i18n.t('letters.mailbox.open.unpaired')));
    expect(pane.querySelector('[aria-busy="true"]')).toBeNull();
  });

  it('goes on with what he reads when the list finds another row for it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    desktop.is = true;
    const letter = (id: string) => ({ ...row(id).newest, who: LETTER, text: `whole text of ${id}`, files: [], later: [], missing: [], more_missing: 0, cut: false });
    const thread = (unread: boolean, last: string, ...ids: string[]) => ({ ...row('a', { unread }), letters: ids.map(letter), earlier: null, last, blockable: false });
    state.pages['box=all'] = { threads: [row('a', { newest: { ...row('b').newest } })], more: false };
    state.threads.b = thread(false, 'b', 'a', 'b');
    open('/contacts?view=mail&open=b');
    await screen.findByText('whole text of b');
    await threadRow('a');
    const pane = document.querySelector('[data-mail-thread-pane]');
    // Another one comes, and the list knows this thread by its oldest and its newest letter alone.
    state.pages['box=all'] = { threads: [row('a', { unread: true, newest: { ...row('c').newest } })], more: false };
    state.threads.b = thread(true, 'c', 'a', 'b', 'c');
    await vi.advanceTimersByTimeAsync(15_000);
    await screen.findByText('whole text of c');
    await vi.advanceTimersByTimeAsync(15_000);
    expect(document.querySelector('[data-mail-thread-pane]')).toBe(pane);
    expect(state.seen).toEqual([]);
  });

  it('hands over what stands in this thread, and a whole address only against a judgement that can be wrong', async () => {
    const handed: object[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path !== '/api/mail/quiet/hand_over') return serve(path, init);
      handed.push(JSON.parse(String(init?.body)));
      return answer({ ok: true });
    });
    state.pages['box=junk'] = { threads: [row('j', { box: 'junk', reason: 'scam', who: BULK }), row('v', { box: 'junk', reason: 'virus', who: BULK })], more: false };
    open('/contacts?view=mail&tab=junk&open=j');
    fireEvent.click(await element('[data-thread-act="notjunk"]'));
    await waitFor(() => expect(handed).toEqual([{ id: 'j', thread: true }]));
    fireEvent.click(await element('[data-thread-act="notjunkall"]'));
    await waitFor(() => expect(handed).toEqual([{ id: 'j', thread: true }, { id: 'j', all: true }]));
    cleanup();
    open('/contacts?view=mail&tab=junk&open=v');
    await element('[data-thread-act="notjunk"]');
    expect(document.querySelector('[data-thread-act="notjunkall"]')).toBeNull();
  });

  it('beside the list, one letter takes the place of the other, and one step back closes it', async () => {
    desktop.is = true;
    state.pages['box=all'] = { threads: [row('a'), row('b')], more: false };
    open('/contacts');
    fireEvent.click(await element('[data-contacts-door="mail"]'));
    fireEvent.click(await threadRow('a'));
    expect(await screen.findByText('whole text of a')).toBeTruthy();
    fireEvent.click(await threadRow('b'));
    expect(await screen.findByText('whole text of b')).toBeTruthy();
    expect(screen.queryByText('whole text of a')).toBeNull();
    // Also after another tab: one step for whatever is open, one for the list.
    state.pages['box=junk'] = { threads: [row('j', { box: 'junk', reason: 'scam' })], more: false };
    fireEvent.click(document.querySelector('[data-mail-tab="junk"]')!);
    fireEvent.click(await threadRow('j'));
    expect(await screen.findByText('whole text of j')).toBeTruthy();
    systemBack();
    expect(where()).toBe('/contacts?view=mail');
    systemBack();
    expect(where()).toBe('/contacts');
  });

  it('is narrowed from a card, and leads back to it', async () => {
    state.pages['box=all&card=f1&bot=release'] = { threads: [row('a')], more: false };
    open('/contacts?friend=f1');
    fireEvent.click((await element('[data-contact-handle="dealing:release"]')).closest('button')!);
    fireEvent.click(await threadRow('a'));
    expect(await screen.findByText('whole text of a')).toBeTruthy();
    systemBack();
    expect(where()).toBe('/contacts?view=mail&friend=f1&with=release');
    fireEvent.click(document.querySelector('[data-mail-page] button')!); // The way back, named after the card.
    expect(where()).toBe('/contacts?friend=f1');
  });

  it('reads on from where a page ended, and all of what is shown again', async () => {
    state.pages['box=all'] = { threads: [row('a')], more: true };
    state.pages['box=all&pages=2'] = { threads: [row('a'), row('b')], more: false };
    open('/contacts?view=mail');
    await threadRow('a');
    fireEvent.click(document.querySelector('[data-mail-more]')!);
    await threadRow('b');
    expect(document.querySelectorAll('[data-thread]')).toHaveLength(2);
    expect(document.querySelector('[data-mail-more]')).toBeNull();
    expect(state.asked).toEqual(['box=all', 'box=all&pages=2']);
  });

  it('searches the list, and still has the words when he comes back from a letter', async () => {
    state.pages['box=all'] = { threads: [row('a'), row('b')], more: false };
    state.pages['box=all&q=wang'] = { threads: [row('b')], more: false };
    open('/contacts?view=mail');
    await threadRow('a');
    fireEvent.change(await element('[data-mail-page] input'), { target: { value: ' wang' } });
    await waitFor(() => expect(document.querySelectorAll('[data-thread]')).toHaveLength(1));
    fireEvent.click(await threadRow('b'));
    expect(await screen.findByText('whole text of b')).toBeTruthy();
    systemBack();
    expect(document.querySelector<HTMLInputElement>('[data-mail-page] input')!.value).toBe(' wang');
    expect(document.querySelectorAll('[data-thread]')).toHaveLength(1);
  });

  it('opens a letter to an Avibe that is no friend by the letter itself, for there is no card', async () => {
    state.pages['box=all'] = { threads: [row('w', { mine: true, delivery: { state: 'left', reason: null, uncertain: false }, who: { ...STRANGER, address: 'qa@harbor' } })], more: false };
    open('/contacts?view=mail');
    const line = await threadRow('w');
    expect(line.textContent).toContain('qa@harbor');
    expect(line.querySelector('[data-thread-state]')).toBeNull();
    fireEvent.click(line);
    expect(where()).toBe('/contacts?view=mail&open=w');
  });

  it('never begins again while a page is on its way, and says that it is', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const second = 'box=all&pages=2';
    state.pages['box=all'] = { threads: [row('a')], more: true };
    state.pages[second] = { threads: [row('a'), row('b')], more: true };
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    apiFetchMock.mockImplementation(async (path) => {
      if (path.endsWith(second)) await held;
      return serve(path);
    });
    open('/contacts?view=mail');
    await threadRow('a');
    const button = () => document.querySelector<HTMLButtonElement>('[data-mail-more]')!;
    fireEvent.click(button());
    await vi.advanceTimersByTimeAsync(40_000);
    expect(button().disabled).toBe(true);
    expect(state.asked).toEqual(['box=all']);
    release();
    await threadRow('b');
    expect(button().disabled).toBe(false);
  });

  it('offers the next page again when it could not be read', async () => {
    const second = 'box=all&pages=2';
    state.pages['box=all'] = { threads: [row('a')], more: true };
    state.pages[second] = { threads: [row('a'), row('b')], more: false };
    let broken = true;
    apiFetchMock.mockImplementation(async (path) => (path.endsWith(second) && broken ? new Response('', { status: 502 }) : serve(path)));
    open('/contacts?view=mail');
    await threadRow('a');
    fireEvent.click(document.querySelector('[data-mail-more]')!);
    await screen.findByText('暂时读不到列表，先显示上次读到的内容。');
    expect(document.querySelector<HTMLButtonElement>('[data-mail-more]')!.disabled).toBe(false);
    broken = false;
    fireEvent.click(document.querySelector('[data-mail-more]')!);
    await threadRow('b');
    expect(document.querySelectorAll('[data-thread]')).toHaveLength(2);
  });

  it('asks again by itself while it is open, because a letter of a friend has no event', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open('/contacts?view=mail');
    await waitFor(() => expect(state.asked).toHaveLength(1));
    state.pages['box=all'] = { threads: [row('new')], more: false };
    await vi.advanceTimersByTimeAsync(15_000);
    await threadRow('new');
  });

  it('never shows an empty list for a card that is gone, nor a box this Avibe does not have', async () => {
    apiFetchMock.mockImplementation(async (path) => (path.includes('card=gone') ? answer({ error: 'changed' }, 409) : serve(path)));
    const first = open('/contacts?friend=gone&with=release&at=a');
    await waitFor(() => expect(where()).toBe('/contacts?view=mail'));
    first.unmount();
    state.strangers = false;
    state.pages['box=strangers'] = { available: false, reason: 'not_offered' };
    open('/contacts?view=strangers');
    await waitFor(() => expect(where()).toBe('/contacts?view=mail'));
  });

  it('leads from a letter to all of the same address, and back step by step', async () => {
    const strange = (id: string) => row(id, { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=all'] = { threads: [strange('s'), row('a'), strange('older')], more: false };
    state.pages['box=strangers&like=s'] = { threads: [strange('s'), strange('older')], more: false, of: 'li@acme' };
    open('/contacts?view=mail');
    fireEvent.click(await threadRow('s'));
    // Back names the list, whichever box the letter lies in.
    expect((await screen.findByRole('button', { name: '邮件' })).textContent).toBe('邮件');
    expect(screen.queryByText('陌生人的来信')).toBeNull();
    fireEvent.click(document.querySelector('[data-letter-face="popover"]')!);
    fireEvent.click(await element('[data-popover-all]'));
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s');
    await threadRow('older');
    expect(document.querySelectorAll('[data-thread]')).toHaveLength(2);
    expect(screen.getByText('仅看：li@acme')).toBeTruthy();
    expect(document.querySelector('[data-mail-tab]')).toBeNull();
    fireEvent.click(await threadRow('older'));
    expect(await screen.findByText('whole text of older')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s&open=older');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s'));
    systemBack();
    expect(await screen.findByText('whole text of s')).toBeTruthy();
    systemBack();
    await waitFor(() => expect(where()).toBe('/contacts?view=mail'));
  });

  it('shows the whole tab again when the letter it was narrowed by is gone, or when he clears it', async () => {
    const strange = (id: string) => row(id, { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=strangers'] = { threads: [strange('s')], more: false };
    state.pages['box=strangers&like=s'] = { threads: [strange('s')], more: false, of: 'li@acme' };
    apiFetchMock.mockImplementation(async (path) => (path.includes('like=gone') ? answer({ error: 'changed' }, 409) : serve(path)));
    open('/contacts?view=mail&tab=strangers&like=gone');
    await threadRow('s');
    expect(where()).toBe('/contacts?view=mail&tab=strangers');
    cleanup();
    open('/contacts?view=mail&tab=strangers&like=s');
    fireEvent.click(await screen.findByRole('button', { name: '清除筛选' }));
    await element('[data-mail-tab="strangers"]');
    expect(where()).toBe('/contacts?view=mail&tab=strangers');
  });

  it('in the window: another list is another step back, and other letters of it are not', async () => {
    desktop.is = true;
    const strange = (id: string) => row(id, { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=strangers'] = { threads: [strange('s'), strange('older')], more: false };
    state.pages['box=strangers&like=s'] = { ...state.pages['box=strangers'], of: 'li@acme' };
    open('/contacts?view=mail&tab=strangers');
    fireEvent.click(await threadRow('older'));
    await screen.findByText('whole text of older');
    fireEvent.click(await threadRow('s'));
    await screen.findByText('whole text of s');
    fireEvent.click(document.querySelector('[data-letter-face="popover"]')!);
    fireEvent.click(await element('[data-popover-all]'));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s&open=s'));
    fireEvent.click(await threadRow('older'));
    fireEvent.click(await threadRow('s'));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s&open=s'));
    systemBack();
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&open=s'));
    systemBack();
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers'));
  });

  it('keeps the letter he reads open when its list has nothing left, and the chip when nothing could be read', async () => {
    state.pages['box=junk&like=j'] = { threads: [], more: false, of: 'x@bulk.example' };
    open('/contacts?view=mail&tab=junk&like=j&open=j');
    expect(await screen.findByText('whole text of j')).toBeTruthy();
    await waitFor(() => expect(state.asked).toContain('box=junk&like=j'));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(where()).toBe('/contacts?view=mail&tab=junk&like=j&open=j');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=junk'));
    cleanup();
    apiFetchMock.mockImplementation(async (path) => (path.includes('like=j') ? answer({ error: 'later' }, 503) : serve(path)));
    open('/contacts?view=mail&tab=junk&like=j');
    fireEvent.click(await screen.findByRole('button', { name: '清除筛选' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=junk'));
  });

  it('stays with one address when a search there finds nothing, also while the words are taken away again', async () => {
    const strange = row('s', { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=strangers&like=s'] = { threads: [strange], more: false, of: 'li@acme' };
    state.pages['box=strangers&like=s&q=nothere'] = { threads: [], more: false, of: 'li@acme' };
    open('/contacts?view=mail&tab=strangers&like=s');
    await threadRow('s');
    fireEvent.change(await element('[data-mail-page] input'), { target: { value: 'nothere' } });
    expect(await screen.findByText('没有匹配的信。')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s');
    fireEvent.change(await element('[data-mail-page] input'), { target: { value: '' } });
    expect(screen.queryByText('没有匹配的信。')).toBeNull();
    await threadRow('s');
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s');
  });

  it('opens a blocked sender card from their face, and leads from a junk stranger popover to all of their junk letters', async () => {
    state.blocked = [{ ...friend, id: 'b1', address: 'wang@acme', name: '老李', state: 'blocked', blocked_at: '2026-12-20T00:00:00Z' }];
    const his = row('j', { box: 'junk', reason: 'blocked', who: { kind: 'friend', id: 'b1', name: null, address: 'li@acme' } });
    const bulkRow = row('jb', { box: 'junk', reason: 'scam', who: BULK });
    state.pages['box=junk'] = { threads: [his, bulkRow], more: false };
    state.pages['box=junk&like=jb'] = { threads: [bulkRow, row('older', { box: 'junk', reason: 'scam', who: BULK })], more: false, of: BULK.address };
    open('/contacts?view=mail&tab=junk');
    fireEvent.click(await threadRow('j'));
    await screen.findByText('whole text of j');
    fireEvent.click(document.querySelector('[data-letter-face="card"]')!);
    await waitFor(() => expect(where()).toBe('/contacts?blocked=b1'));
    systemBack();
    await screen.findByText('whole text of j');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    fireEvent.click(await threadRow('jb'));
    await screen.findByText('whole text of jb');
    fireEvent.click(document.querySelector('[data-letter-face="popover"]')!);
    fireEvent.click(await element('[data-popover-all]'));
    await threadRow('older');
    expect(where()).toBe('/contacts?view=mail&tab=junk&like=jb');
    expect(screen.getByText(`仅看：${BULK.address}`)).toBeTruthy();
  });

  it('opens a contact card from their face and lets the newest letter fold and unfold', async () => {
    state.pages['box=all'] = { threads: [row('a')], more: false };
    open('/contacts?view=mail');
    fireEvent.click(await threadRow('a'));
    await screen.findByText('whole text of a');
    const toggle = document.querySelector<HTMLButtonElement>('[data-letter-toggle="a"]')!;
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(document.querySelector('[data-letter-face="card"]')!);
    await waitFor(() => expect(where()).toBe('/contacts?friend=f1'));
  });

  it('moves between the tabs by the arrow keys, and never loses the focus when a letter is closed', async () => {
    state.pages['box=junk'] = { threads: [row('j', { box: 'junk', reason: 'scam', who: BULK })], more: false };
    state.pages['box=junk&like=j'] = { ...state.pages['box=junk'], of: 'li@acme' };
    open('/contacts?view=mail');
    const all = await screen.findByRole('tab', { name: '全部' });
    all.focus();
    fireEvent.keyDown(all, { key: 'ArrowLeft' });
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=junk'));
    await waitFor(() => expect(document.activeElement?.getAttribute('data-mail-tab')).toBe('junk'));
    expect(screen.getByRole('tab', { name: '全部' }).tabIndex).toBe(-1);
    cleanup();
    // Narrowed there are no tabs, and the row he came by is gone with its letter.
    open('/contacts?view=mail&tab=junk&like=j');
    fireEvent.click(await threadRow('j'));
    await screen.findByText('whole text of j');
    state.pages['box=junk&like=j'] = { threads: [row('older', { box: 'junk', reason: 'scam', who: BULK })], more: false, of: 'li@acme' };
    document.querySelector('[data-thread="j"]')?.removeAttribute('data-thread');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(document.activeElement?.getAttribute('aria-label')).toBe('清除筛选'));
  });

  it('hangs a letter above the box of its partner, keeps what stood there, sends nothing, and never one of junk', async () => {
    drafts.getSessionDraft.mockResolvedValue({ text: 'half a thought' });
    drafts.setSessionDraft.mockResolvedValue({ ok: true });
    const strange = row('s', { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=all'] = { threads: [row('a'), strange, row('w', { mine: true, delivery: { state: 'taken', reason: null, uncertain: false } }), row('gone', { partner: { bot: 'former', name: '前任', address: 'former@studio' } })], more: false };
    state.pages['box=junk'] = { threads: [row('j', { box: 'junk', reason: 'scam', who: BULK })], more: false };
    for (const id of ['a', 's', 'w']) {
      open('/contacts?view=mail');
      fireEvent.click(await threadRow(id));
      fireEvent.click(await screen.findByRole('button', { name: '和发布负责人聊这封' }));
      await waitFor(() => expect(where()).toBe('/chat/ses_release?view=chat'));
      expect(sessionDraftQuotes.get('ses_release')).toMatchObject({ message_id: `letter:${id}`, kind: 'letter', state: 'ok', letter: { id, title: `title ${id}` } });
      expect(drafts.setSessionDraft).toHaveBeenLastCalledWith('ses_release', 'half a thought');
      cleanup();
    }
    expect(apiFetchMock.mock.calls.filter(([, init]) => init?.method && init.method !== 'GET')).toEqual([]);
    // Offline: with what this device holds.
    drafts.getSessionDraft.mockRejectedValue(new Error('offline'));
    drafts.getCachedSessionDraft.mockReturnValue('typed here');
    open('/contacts?view=mail&open=s');
    fireEvent.click(await screen.findByRole('button', { name: '和发布负责人聊这封' }));
    await waitFor(() => expect(drafts.setSessionDraft).toHaveBeenLastCalledWith('ses_release', 'typed here'));
    cleanup();
    for (const [entry, id] of [['/contacts?view=mail&tab=junk', 'j'], ['/contacts?view=mail', 'gone']]) {
      open(entry);
      fireEvent.click(await threadRow(id));
      await screen.findByText(id === 'j' ? 'whole text of j' : /whole text of/);
      if (id === 'j') expect(screen.queryByRole('button', { name: /聊这封/ })).toBeNull();
      cleanup();
    }
  });

  it('leaves out a letter whose reason or place it does not know, and never says one of ours arrived when it cannot tell', async () => {
    state.pages['box=all'] = {
      threads: [row('odd', { box: 'strangers', reason: 'something new' }), row('odd2', { box: 'elsewhere' }), row('mine', { mine: true, state: 'teleported', partner: { bot: 'release', name: 'release', address: 'release@studio' } })], more: false,
    };
    open('/contacts?view=mail');
    const mine = await threadRow('mine');
    expect(mine.textContent).toContain('发布负责人');
    expect(document.querySelectorAll('[data-thread]')).toHaveLength(1);
    expect(mine.querySelector('[data-thread-state]')).toBeTruthy();
  });

  it('returns to the Inbox when opened from the Inbox (phone and desktop) or by a push, and back to 邮件 when opened from 邮件', async () => {
    const strangerRow = row('s1', { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=strangers'] = { threads: [strangerRow], more: false };
    const prevState = window.history.state;

    try {
      // 1. Opened from Inbox row on phone -> top-left says 收件箱, Back pops one step to /inbox.
      window.history.replaceState({ idx: 1 }, '');
      open(['/inbox', { pathname: '/contacts', search: '?view=mail&tab=strangers&open=s1&from=inbox', state: { fromInboxRow: true } }]);
      const phoneBack = await element('[data-thread-back]');
      expect(phoneBack.textContent).toContain('收件箱');
      fireEvent.click(phoneBack);
      await waitFor(() => expect(where()).toBe('/inbox'));
      cleanup();

      // 2. Opened from Inbox row on desktop -> top-left page back button says 收件箱, Back pops to /inbox.
      desktop.is = true;
      window.history.replaceState({ idx: 1 }, '');
      open(['/inbox', { pathname: '/contacts', search: '?view=mail&tab=strangers&open=s1&from=inbox', state: { fromInboxRow: true } }]);
      await element('[data-thread-open="s1"]');
      const desktopBack = screen.getByRole('button', { name: '收件箱' });
      fireEvent.click(desktopBack);
      await waitFor(() => expect(where()).toBe('/inbox'));
      cleanup();

      // 3. Opened by a push tapped in a running app (previous entry is a chat, no fromInboxRow state) -> goes to /inbox, not /chat/x.
      desktop.is = false;
      window.history.replaceState({ idx: 1 }, '');
      open(['/chat/x', '/contacts?view=mail&tab=strangers&open=s1&from=inbox']);
      const warmPushBack = await element('[data-thread-back]');
      expect(warmPushBack.textContent).toContain('收件箱');
      fireEvent.click(warmPushBack);
      await waitFor(() => expect(where()).toBe('/inbox'));
      cleanup();

      // 4. Opened by the push URL with no earlier in-app history -> top-left says 收件箱, Back goes to /inbox.
      desktop.is = false;
      window.history.replaceState({ idx: 0 }, '');
      open('/contacts?view=mail&tab=strangers&open=s1');
      const pushBack = await element('[data-thread-back]');
      expect(pushBack.textContent).toContain('收件箱');
      fireEvent.click(pushBack);
      await waitFor(() => expect(where()).toBe('/inbox'));
      cleanup();

      // 5. Opened from 「邮件」 -> top-left says 邮件, Back returns to 「邮件」 (not /inbox).
      window.history.replaceState({ idx: 1 }, '');
      open('/contacts?view=mail&tab=strangers');
      fireEvent.click(await threadRow('s1'));
      const mailBack = await element('[data-thread-back]');
      expect(mailBack.textContent).toContain('邮件');
      fireEvent.click(mailBack);
      await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers'));
    } finally {
      window.history.replaceState(prevState, '');
    }
  });

  it('stays on the letter without jumping after adding or blocking a stranger opened from the Inbox', async () => {
    const strangerRow = row('s2', { box: 'strangers', reason: 'avibe', who: STRANGER });
    state.pages['box=strangers'] = { threads: [strangerRow], more: false };
    const prevState = window.history.state;

    try {
      window.history.replaceState({ idx: 1 }, '');
      open(['/inbox', '/contacts?view=mail&tab=strangers&open=s2&from=inbox']);
      await element('[data-thread-open="s2"]');

      // Adding to Contacts keeps the user on the letter.
      fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
      await waitFor(() => expect(apiFetchMock).toHaveBeenCalledWith('/api/mail/friends/add', expect.anything()));
      expect(where()).toBe('/contacts?view=mail&tab=strangers&open=s2&from=inbox');
      expect(document.querySelector('[data-thread-open="s2"]')).not.toBeNull();

      // Blocking also keeps the user on the letter (no jump away).
      fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
      fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '拉黑' }));
      expect(await screen.findByText('已拉黑')).toBeTruthy();
      expect(state.acts).toEqual(['block s2']);
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(where()).toBe('/contacts?view=mail&tab=strangers&open=s2&from=inbox');
      expect(document.querySelector('[data-thread-open="s2"]')).not.toBeNull();
    } finally {
      window.history.replaceState(prevState, '');
    }
  });

  describe('blocking a stranger, and reporting the letter', () => {
    /** Opens a stranger's letter and asks to block its writer. */
    const ask = async (who: object = STRANGER, reason = 'avibe') => {
      state.pages['box=strangers'] = { threads: [row('s1', { box: 'strangers', reason, who })], more: false };
      open('/contacts?view=mail&tab=strangers');
      fireEvent.click(await threadRow('s1'));
      await element('[data-thread-open="s1"]');
      fireEvent.click(await screen.findByRole('button', { name: '拉黑' }));
      return within(await screen.findByRole('dialog'));
    };
    const CLOSED = '/contacts?view=mail&tab=strangers';
    /** An answer that comes when the test says so. */
    const held = () => {
      let give!: (response: Response) => void;
      const response = new Promise<Response>((resolve) => { give = resolve; });
      return { response, give: (answered: Response) => act(async () => give(answered)) };
    };
    /** The open thread, as the server has it by now. */
    const byNow = (more: Parameters<typeof row>[1], ...ids: string[]) => {
      const { people: [who], newest, ...facts } = row('s1', { box: 'strangers', reason: 'avibe', who: STRANGER, blockable: true, ...more });
      state.threads['s1'] = {
        ...facts, people: [who], newest, earlier: null, last: ids[ids.length - 1],
        letters: ids.map((id, n) => ({ ...newest, id, at: `2026-12-26T0${n + 1}:00:00Z`, who, text: `whole text of ${id}`, files: [], later: [], missing: [], more_missing: 0, cut: false })),
      };
    };
    const press = (name: string) => fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name }));

    it('asks first, with nothing ticked, and does nothing when he cancels', async () => {
      const dialog = await ask();
      expect(dialog.getByRole('checkbox', { name: '同时举报这封信' }).getAttribute('aria-checked')).toBe('false');
      press('取消');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(state.acts).toEqual([]);
      expect(document.querySelector('[data-thread-open="s1"]')).not.toBeNull();
    });

    it('blocks alone where nothing is ticked, and blocks before it reports where it is', async () => {
      await ask();
      press('拉黑');
      expect(await screen.findByText('已拉黑')).toBeTruthy();
      expect(state.acts).toEqual(['block s1']);
      await waitFor(() => expect(where()).toBe(CLOSED));
      cleanup();

      state.acts = [];
      const dialog = await ask();
      fireEvent.click(dialog.getByRole('checkbox'));
      press('拉黑并举报');
      expect(await screen.findByText('已拉黑并举报')).toBeTruthy();
      expect(state.acts).toEqual(['block s1', 'report s1']);
      await waitFor(() => expect(where()).toBe(CLOSED));
    });

    it('says that only the report did not get through, and then tries only the report again', async () => {
      const dialog = await ask();
      fireEvent.click(dialog.getByRole('checkbox'));
      // An answer that got lost counts as not sent.
      state.refuse = [answer({}), answer({ error: 'later' }, 503), new Response('bad gateway', { status: 502 })];
      press('拉黑并举报');
      expect(await screen.findByText('已经拉黑了，举报没有发出去。')).toBeTruthy();
      press('再试一次');
      await waitFor(() => expect(state.acts).toEqual(['block s1', 'report s1', 'report s1']));
      await waitFor(() => expect(within(screen.getByRole('dialog')).getByRole('button', { name: '再试一次' })).toHaveProperty('disabled', false));
      expect(where()).toBe('/contacts?view=mail&tab=strangers&open=s1');
      press('再试一次');
      expect(await screen.findByText('已拉黑并举报')).toBeTruthy();
      expect(state.acts).toEqual(['block s1', 'report s1', 'report s1', 'report s1']);
      await waitFor(() => expect(where()).toBe(CLOSED));
    });

    it('offers no other try once the reports of today are used up', async () => {
      const dialog = await ask();
      fireEvent.click(dialog.getByRole('checkbox'));
      state.refuse = [answer({}), answer({ error: 'limit', retry_after: 3600 }, 409)];
      press('拉黑并举报');
      expect(await screen.findByText('今天举报的次数用完了，举报没有发出去。')).toBeTruthy();
      expect(screen.getByText('已经拉黑了。')).toBeTruthy();
      expect(screen.queryByRole('button', { name: '再试一次' })).toBeNull();
      fireEvent.click(within(screen.getByRole('dialog')).getAllByRole('button', { name: '关闭' })[0]);
      await waitFor(() => expect(where()).toBe(CLOSED));
      expect(state.acts).toEqual(['block s1', 'report s1']);
    });

    it('reports nothing where the block failed, and does not block twice where only its answer was lost', async () => {
      const dialog = await ask();
      fireEvent.click(dialog.getByRole('checkbox'));
      state.refuse = [answer({ error: 'later' }, 503)];
      press('拉黑并举报');
      expect(await screen.findByText('没有拉黑，再试一次。')).toBeTruthy();
      expect(state.acts).toEqual(['block s1']);

      state.refuse = [new Response('bad gateway', { status: 502 })];
      byNow({ box: 'junk', reason: 'blocked', blockable: false }, 's1');
      press('拉黑并举报');
      // The thread, read again, lies in Junk: he is blocked.
      await waitFor(() => expect(state.acts).toEqual(['block s1', 'block s1']));
      await waitFor(() => expect(within(screen.getByRole('dialog')).queryByRole('alert')).toBeNull());
      await waitFor(() => expect(document.querySelector('[data-thread-act="block"]')).toBeNull());
      press('拉黑并举报');
      expect(await screen.findByText('已拉黑并举报')).toBeTruthy();
      expect(state.acts).toEqual(['block s1', 'block s1', 'report s1']);
    });

    it('does what was ticked when he pressed: the box is shut while it runs', async () => {
      const dialog = await ask();
      const box = dialog.getByRole('checkbox') as HTMLButtonElement;
      fireEvent.click(box);
      const report = held();
      state.refuse = [answer({}), report.response];
      press('拉黑并举报');
      await waitFor(() => expect(state.acts).toEqual(['block s1', 'report s1']));
      fireEvent.click(box);
      expect(box.getAttribute('aria-checked')).toBe('true');
      await report.give(answer({ error: 'later' }, 503));
      press('再试一次');
      expect(await screen.findByText('已拉黑并举报')).toBeTruthy();
      expect(state.acts).toEqual(['block s1', 'report s1', 'report s1']);
    });

    it('blocks and reports the letter he was asked about, whatever comes under the open question', async () => {
      const dialog = await ask();
      fireEvent.click(dialog.getByRole('checkbox'));
      byNow({}, 's1', 's9');
      document.dispatchEvent(new Event('visibilitychange'));
      await element('[data-letter="s9"]');
      press('拉黑并举报');
      expect(await screen.findByText('已拉黑并举报')).toBeTruthy();
      expect(state.acts).toEqual(['block s1', 'report s1']);
    });

    it('does not take him for blocked because somebody else in the thread is', async () => {
      await ask();
      byNow({ box: 'junk', reason: 'blocked', who: { ...STRANGER, address: 'other@elsewhere' }, blockable: false }, 's1');
      document.dispatchEvent(new Event('visibilitychange'));
      await waitFor(() => expect(document.querySelector('[data-thread-act="block"]')).toBeNull());
      press('拉黑');
      await waitFor(() => expect(state.acts).toEqual(['block s1']));
    });

    it('tells him what did not get through, also when he has left the letter meanwhile', async () => {
      await ask();
      const block = held();
      state.refuse = [block.response];
      press('拉黑');
      await waitFor(() => expect(state.acts).toEqual(['block s1']));
      systemBack();
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      await block.give(answer({ error: 'later' }, 503));
      expect(await screen.findByText('没有拉黑，再试一次。')).toBeTruthy();
      cleanup();

      state.acts = [];
      const dialog = await ask();
      fireEvent.click(dialog.getByRole('checkbox'));
      const report = held();
      state.refuse = [answer({}), report.response];
      press('拉黑并举报');
      await waitFor(() => expect(state.acts).toEqual(['block s1', 'report s1']));
      systemBack();
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      await report.give(answer({ error: 'later' }, 503));
      expect(await screen.findByText('已经拉黑了，举报没有发出去。')).toBeTruthy();
      // He is where he went: nothing takes him another step back.
      expect(where()).toBe(CLOSED);
    });

    it.each([['phone', false], ['window', true]])('leaves the letter he has opened meanwhile open when a slow block is through (%s)', async (_, wide) => {
      desktop.is = wide;
      state.pages['box=strangers'] = {
        threads: [row('s1', { box: 'strangers', reason: 'avibe', who: STRANGER }), row('s2', { box: 'strangers', reason: 'outside', who: BULK })], more: false,
      };
      open('/contacts?view=mail&tab=strangers');
      fireEvent.click(await threadRow('s1'));
      await element('[data-thread-open="s1"]');
      fireEvent.click(await screen.findByRole('button', { name: '拉黑' }));
      await screen.findByRole('dialog');
      const block = held();
      state.refuse = [block.response];
      press('拉黑');
      await waitFor(() => expect(state.acts).toEqual(['block s1']));
      systemBack();
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      fireEvent.click(await threadRow('s2'));
      await element('[data-thread-open="s2"]');
      await block.give(answer({}));
      expect(await screen.findByText('已拉黑')).toBeTruthy();
      expect(where()).toBe(`${CLOSED}&open=s2`);
      expect(document.querySelector('[data-thread-open="s2"]')).not.toBeNull();
    });

    it('asks nothing of a stranger at another Avibe before Contacts are read', async () => {
      const contacts = held();
      state.contacts = contacts.response;
      state.pages['box=strangers'] = { threads: [row('s1', { box: 'strangers', reason: 'avibe', who: { ...STRANGER, address: 'qa@harbor' } })], more: false };
      open('/contacts?view=mail&tab=strangers&open=s1');
      await element('[data-thread-open="s1"]');
      expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();
      await contacts.give(answer({ cannot_check: false, friends: [friend], proposals: [], sent: [], blocked: [] }));
      fireEvent.click(await screen.findByRole('button', { name: '拉黑' }));
      expect(within(await screen.findByRole('dialog')).getByText('拉黑 qa@harbor？')).toBeTruthy();
    });

    it('names what is blocked: the address, or the whole Avibe where nobody else of it stands in Contacts', async () => {
      expect((await ask({ ...STRANGER, name: '小王' })).getByText('拉黑 acme 这台 Avibe？')).toBeTruthy();
      cleanup();
      // wang@harbor is in Contacts and stays.
      expect((await ask({ ...STRANGER, address: 'qa@harbor' })).getByText('拉黑 qa@harbor？')).toBeTruthy();
      cleanup();
      expect((await ask({ ...BULK, name: '小王' }, 'outside')).getByText('拉黑 x@bulk.example？')).toBeTruthy();
    });
  });

  it('keeps an explicitly folded newest letter folded when a newer letter arrives on refresh', async () => {
    const base = row('l1');
    const makeLetter = (id: string, at: string) => ({
      id, at, mine: false, who: LETTER, text: `whole text of ${id}`, files: [], later: [], missing: [], more_missing: 0, cut: false,
    });
    const l1 = makeLetter('l1', '2026-12-26T01:00:00Z');
    const l2 = makeLetter('l2', '2026-12-26T02:00:00Z');
    const l3 = makeLetter('l3', '2026-12-26T03:00:00Z');
    state.threads['l1'] = { ...base, count: 2, letters: [l1, l2], earlier: null, last: 'l2', blockable: false };

    open('/contacts?view=mail&open=l1');
    await element('[data-letter="l2"][data-letter-open]');

    // Fold the current newest letter (l2) explicitly.
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-letter-toggle="l2"]')!);
    expect(document.querySelector('[data-letter="l2"][data-letter-open]')).toBeNull();

    // A newer letter (l3) arrives on refresh; l2 must remain folded while l3 opens.
    state.threads['l1'] = { ...base, count: 3, letters: [l1, l2, l3], earlier: null, last: 'l3', blockable: false };
    document.dispatchEvent(new Event('visibilitychange'));
    await element('[data-letter="l3"][data-letter-open]');
    expect(document.querySelector('[data-letter="l2"][data-letter-open]')).toBeNull();
    expect(document.querySelector('[data-letter="l1"][data-letter-open]')).not.toBeNull();
  });

  it('returns to the letter (with 邮件 on the back button) when opening a contact card from a letter face, on phone and desktop', async () => {
    const prevState = window.history.state;
    const friendRow = row('a1', { box: 'all', who: LETTER });
    state.pages['box=all'] = { threads: [friendRow], more: false };

    try {
      // 1. Phone: open letter -> tap friend's face -> FriendCardView shows 邮件 -> tap 邮件 -> returns to letter.
      desktop.is = false;
      window.history.replaceState({ idx: 0 }, '');
      open('/contacts?view=mail&open=a1');
      const face = await element('[data-letter-face="card"]');
      window.history.replaceState({ idx: 1 }, '');
      fireEvent.click(face);
      await waitFor(() => expect(where()).toBe('/contacts?friend=f1'));
      const backBtn = await element('[data-card-back]');
      expect(backBtn.textContent).toContain('邮件');
      fireEvent.click(backBtn);
      await waitFor(() => expect(where()).toBe('/contacts?view=mail&open=a1'));
      cleanup();

      // 2. Desktop / App: same flow shows 邮件 on the card and goes back to the letter.
      desktop.is = true;
      window.history.replaceState({ idx: 0 }, '');
      open('/contacts?view=mail&open=a1');
      const deskFace = await element('[data-letter-face="card"]');
      window.history.replaceState({ idx: 1 }, '');
      fireEvent.click(deskFace);
      await waitFor(() => expect(where()).toBe('/contacts?friend=f1'));
      const deskBack = await element('[data-card-back]');
      expect(deskBack.textContent).toContain('邮件');
      fireEvent.click(deskBack);
      await waitFor(() => expect(where()).toBe('/contacts?view=mail&open=a1'));
    } finally {
      window.history.replaceState(prevState, '');
    }
  });

  it('opens a multi-letter thread from the list on its newest letter so only the newest stands open, and keeps the list row highlighted when a newer letter arrives', async () => {
    desktop.is = true;
    const l1 = { id: 'm1', at: '2026-12-26T01:00:00Z', mine: false, who: LETTER, text: 'older letter', files: [], later: [], missing: [], more_missing: 0, cut: false };
    const l2 = { id: 'm2', at: '2026-12-26T02:00:00Z', mine: false, who: LETTER, text: 'newest letter', files: [], later: [], missing: [], more_missing: 0, cut: false };
    const multi = {
      ...row('m1'),
      count: 2,
      newest: { id: 'm2', at: '2026-12-26T02:00:00Z', mine: false, text: 'newest letter' },
    };
    state.pages['box=all'] = { threads: [multi], more: false };
    state.threads['m2'] = { ...multi, letters: [l1, l2], earlier: null, last: 'm2', blockable: false };

    open('/contacts?view=mail');
    fireEvent.click(await threadRow('m1'));
    await element('[data-letter="m2"][data-letter-open]');
    expect(where()).toBe('/contacts?view=mail&open=m2');
    expect(document.querySelector('[data-letter="m1"][data-letter-open]')).toBeNull();
    expect((await threadRow('m1')).getAttribute('aria-current')).toBe('true');

    // A newer letter arrives while reading: row.newest.id moves to m3, yet the row stays highlighted.
    const l3 = { id: 'm3', at: '2026-12-26T03:00:00Z', mine: false, who: LETTER, text: 'arrived while reading', files: [], later: [], missing: [], more_missing: 0, cut: false };
    state.pages['box=all'] = {
      threads: [{ ...multi, count: 3, newest: { id: 'm3', at: '2026-12-26T03:00:00Z', mine: false, text: 'arrived while reading' } }],
      more: false,
    };
    state.threads['m2'] = { ...multi, letters: [l1, l2, l3], earlier: null, last: 'm3', blockable: false };
    document.dispatchEvent(new Event('visibilitychange'));
    await waitFor(() => expect(document.querySelector('[data-letter="m3"]')).not.toBeNull());
    await waitFor(async () => expect((await threadRow('m1')).textContent).toContain('arrived while reading'));
    expect((await threadRow('m1')).getAttribute('aria-current')).toBe('true');
  });
});

describe('addresses of 「邮件」', () => {
  const read = (search: string) => readMailSelection(new URLSearchParams(search));

  it.each([
    ['?view=quiet', '/contacts?view=mail&tab=junk'],
    ['?view=quiet&sender=0f8e-b1', '/contacts?view=mail&tab=junk&friend=0f8e-b1'],
    ['?view=quiet&sender=01MAWRYT', '/contacts?view=mail&tab=junk&like=01MAWRYT'],
    ['?view=strangers&sender=01MAWRYT', '/contacts?view=mail&tab=strangers&like=01MAWRYT'],
    ['?view=strangers', '/contacts?view=mail&tab=strangers'],
    ['?letter=L&sender=b1', '/contacts?view=mail&tab=junk&open=L'],
    ['?stranger=L&sender=L&fromOlder=1', '/contacts?view=mail&tab=strangers&open=L'],
    ['?view=mail&tab=junk&letter=L', '/contacts?view=mail&tab=junk&open=L'],
    ['?view=mail&friend=f1&with=main&of=f1&by=main&read=L', '/contacts?view=mail&friend=f1&with=main&open=L'],
    ['?friend=f1&with=main', '/contacts?view=mail&friend=f1&with=main'],
    ['?friend=f1&with=main&at=L', '/contacts?view=mail&friend=f1&with=main&open=L'],
  ])('%s from before opens the same thing', (old, now) => {
    const selection = read(old)!;
    expect(mailPath(selection)).toBe(now);
    expect(read(now.split('?')[1])).toEqual(selection);
  });

  it('names one partner of another Avibe of his only with its card', () => {
    const one = '/contacts?view=mail&friend=o1&name=ops&with=main';
    expect(mailPath(read('?view=mail&friend=o1&name=ops&with=main')!)).toBe(one);
    expect(mailPath(read('?view=mail&name=ops')!)).toBe('/contacts?view=mail');
  });

  it('narrows by a letter only where there is no card', () => {
    expect(mailPath(read('?view=mail&tab=junk&like=L&open=M')!)).toBe('/contacts?view=mail&tab=junk&like=L&open=M');
    expect(mailPath(read('?view=mail&like=L')!)).toBe('/contacts?view=mail');
    expect(mailPath(read('?view=mail&tab=junk&friend=f1&like=L')!)).toBe('/contacts?view=mail&tab=junk&friend=f1');
  });

  it.each(['', '?ask=q1', '?friend=f1', '?blocked=b1'])('%s is something else', (search) => {
    expect(read(search)).toBeNull();
  });
});
