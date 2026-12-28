/* @vitest-environment jsdom */
// 「邮件」: which list the page asks for, what a tap opens, and where Back leads. The views have tests of their own.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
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

const row = (id: string, more: object = {}) => ({
  id, at: '2026-12-26T01:00:00Z', mine: false, box: 'letters', who: { kind: 'friend', id: 'f1', name: '小王', address: 'wang@harbor' },
  partner: { bot: 'release', name: '发布负责人' }, title: `title ${id}`, first: `first words of ${id}`, files: 0, read: false,
  state: null, reason: null, uncertain: false, ...more,
});
const friend = {
  id: 'f1', avibe: 'harbor', address: 'wang@harbor', name: '小王', named: true, remark: null, since: '2026-12-01T00:00:00Z', state: 'friend',
  added_by: { kind: 'owner', bot: null }, key_changed: null, same_owner: false, last: '2026-12-26T01:00:00Z',
  with: [{ bot: 'release', name: '发布负责人', letters: 2, last: '2026-12-26T01:00:00Z' }],
};
const drafts = { getSessionDraft: vi.fn(), getCachedSessionDraft: vi.fn(), setSessionDraft: vi.fn() };
const state = { pages: {} as Record<string, object>, asked: [] as string[], strangers: true, more: 0, blocked: [] as object[] };
const answer = (body: object, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function serve(path: string): Response {
  const [route, query = ''] = path.split('?');
  const get = new URLSearchParams(query);
  if (route === '/api/mail/letters') {
    state.asked.push(query);
    return state.pages[query] ? answer(state.pages[query]) : answer({ letters: [], next: null });
  }
  if (route === '/api/mail/friends') return answer({ cannot_check: false, friends: [friend], requests: [], proposals: [], sent: [], blocked: state.blocked });
  if (route === '/api/mail/friends/count') return answer({ waiting: 0 });
  if (route === '/api/mail/friends/read') {
    const id = get.get('at') ?? 'newest';
    return answer({
      id, mine: false, partner: { bot: 'release', name: '发布负责人' }, friend: { address: 'wang@harbor', name: '小王' }, address: 'wang@harbor',
      at: '2026-12-26T01:00:00Z', subject: '', text: `whole text of ${id}`, state: null, reason: null, uncertain: false, older: null, more: 0,
    });
  }
  if (route === '/api/mail/strangers') return state.strangers ? answer({ count: 1, senders: [] }) : answer({ available: false, reason: 'not_offered' });
  if (route === '/api/mail/quiet') return answer({ count: 0, senders: [] });
  if (route === '/api/mail/mailboxes') return answer({ available: true, avibe: 'studio', bots: [], registering: false });
  if (route === '/api/mail/strangers/stranger' || route === '/api/mail/quiet/letter') {
    const strange = route.endsWith('stranger');
    return answer({
      id: get.get('id'), address: 'li@acme', name: null, to: { bot: 'release', name: '发布负责人' }, at: '2026-12-26T01:00:00Z', reason: strange ? 'avibe' : 'scam',
      friend: false, verified: true, first: true, subject: '', text: `whole text of ${get.get('id')}`, more: state.more, older: state.more ? 'older' : null, gone_at: null, gone_on: '2027-01-25',
    });
  }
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
const letterRow = (id: string) => element(`[data-letter="${id}"]`);

function open(entry: string) {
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
    <MemoryRouter initialEntries={[entry]}>
      <RouteSurfaceActiveContext.Provider value>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
            <BotsContext.Provider value={bots}>
              <Routes><Route path="/contacts/:handle?" element={<ContactsPage />} /><Route path="*" element={null} /></Routes>
              <Where />
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  Object.assign(state, { pages: {}, asked: [], strangers: true, more: 0, blocked: [] });
  desktop.is = false;
  apiFetchMock.mockImplementation(async (path) => serve(path));
  await i18n.changeLanguage('zh');
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

describe('「邮件」 in 通讯录', () => {
  it('is reached by one door, and every kind of letter opens where it belongs', async () => {
    state.pages['box=all'] = {
      letters: [row('a'), row('s', { box: 'strangers', reason: 'avibe', who: { kind: 'stranger', id: null, name: null, address: 'li@acme' } })], next: null,
    };
    state.pages['box=junk'] = { letters: [row('j', { box: 'junk', reason: 'scam', who: { kind: 'address', id: null, name: null, address: 'x@bulk.example' } })], next: null };
    open('/contacts');
    fireEvent.click(await element('[data-contacts-door="mail"]'));
    expect(screen.queryByText('陌生人的来信')).toBeNull();
    fireEvent.click(await letterRow('a'));
    expect(await screen.findByText('whole text of a')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&of=f1&by=release&read=a');
    systemBack();
    fireEvent.click(await letterRow('s'));
    expect(await screen.findByText('whole text of s')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&stranger=s');
    systemBack();
    await waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-letter="s"]')));
    fireEvent.click(document.querySelector('[data-letters-tab="junk"]')!);
    fireEvent.click(await letterRow('j'));
    expect(await screen.findByText('whole text of j')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&tab=junk&letter=j');
    systemBack();
    expect(where()).toBe('/contacts?view=mail&tab=junk');
    systemBack();
    expect(where()).toBe('/contacts');
  });

  it('beside the list, one letter takes the place of the other, and one step back closes it', async () => {
    desktop.is = true;
    state.pages['box=all'] = { letters: [row('a'), row('b')], next: null };
    open('/contacts');
    fireEvent.click(await element('[data-contacts-door="mail"]'));
    fireEvent.click(await letterRow('a'));
    expect(await screen.findByText('whole text of a')).toBeTruthy();
    fireEvent.click(await letterRow('b'));
    expect(await screen.findByText('whole text of b')).toBeTruthy();
    expect(screen.queryByText('whole text of a')).toBeNull();
    // Also after another tab: one step for whatever is open, one for the list.
    state.pages['box=junk'] = { letters: [row('j', { box: 'junk', reason: 'scam' })], next: null };
    fireEvent.click(document.querySelector('[data-letters-tab="junk"]')!);
    fireEvent.click(await letterRow('j'));
    expect(await screen.findByText('whole text of j')).toBeTruthy();
    systemBack();
    expect(where()).toBe('/contacts?view=mail');
    systemBack();
    expect(where()).toBe('/contacts');
  });

  it('is narrowed from a card, and leads back to it', async () => {
    state.pages['box=all&card=f1&bot=release'] = { letters: [row('a')], next: null };
    open('/contacts?friend=f1');
    fireEvent.click((await element('[data-contact-handle="dealing:release"]')).closest('button')!);
    fireEvent.click(await letterRow('a'));
    expect(await screen.findByText('whole text of a')).toBeTruthy();
    systemBack();
    expect(where()).toBe('/contacts?view=mail&friend=f1&with=release');
    fireEvent.click(document.querySelector('[data-letters-page] button')!); // The way back, named after the card.
    expect(where()).toBe('/contacts?friend=f1');
  });

  it('reads on from where a page ended, and all of what is shown again', async () => {
    state.pages['box=all'] = { letters: [row('a')], next: '2026|a' };
    state.pages[`box=all&before=${encodeURIComponent('2026|a')}`] = { letters: [row('b')], next: null };
    open('/contacts?view=mail');
    await letterRow('a');
    fireEvent.click(document.querySelector('[data-letters-more]')!);
    await letterRow('b');
    expect(document.querySelectorAll('[data-letter]')).toHaveLength(2);
    expect(document.querySelector('[data-letters-more]')).toBeNull();
    expect(state.asked).toEqual(['box=all', 'box=all', `box=all&before=${encodeURIComponent('2026|a')}`]);
  });

  it('searches the list, and still has the words when he comes back from a letter', async () => {
    state.pages['box=all'] = { letters: [row('a'), row('b')], next: null };
    state.pages['box=all&q=wang'] = { letters: [row('b')], next: null };
    open('/contacts?view=mail');
    await letterRow('a');
    fireEvent.change(await element('[data-letters-page] input'), { target: { value: ' wang' } });
    await waitFor(() => expect(document.querySelectorAll('[data-letter]')).toHaveLength(1));
    fireEvent.click(await letterRow('b'));
    expect(await screen.findByText('whole text of b')).toBeTruthy();
    systemBack();
    expect(document.querySelector<HTMLInputElement>('[data-letters-page] input')!.value).toBe(' wang');
    expect(document.querySelectorAll('[data-letter]')).toHaveLength(1);
  });

  it('opens a letter to an Avibe that is no friend by the letter itself, for there is no card', async () => {
    state.pages['box=all'] = { letters: [row('w', { mine: true, state: 'left', who: { kind: 'stranger', id: null, name: null, address: 'qa@harbor' } })], next: null };
    open('/contacts?view=mail');
    const line = await letterRow('w');
    expect(line.textContent).toContain('qa@harbor');
    expect(line.querySelector('[data-letter-state]')).toBeNull();
    fireEvent.click(line);
    expect(where()).toBe('/contacts?view=mail&of=w&by=release&read=w');
  });

  it('never begins again while a page is on its way, and says that it is', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const second = `box=all&before=${encodeURIComponent('2026|a')}`;
    state.pages['box=all'] = { letters: [row('a')], next: '2026|a' };
    state.pages[second] = { letters: [row('b')], next: '2026|b' };
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    apiFetchMock.mockImplementation(async (path) => {
      if (path.endsWith(second)) await held;
      return serve(path);
    });
    open('/contacts?view=mail');
    await letterRow('a');
    const button = () => document.querySelector<HTMLButtonElement>('[data-letters-more]')!;
    fireEvent.click(button());
    await vi.advanceTimersByTimeAsync(40_000);
    expect(button().disabled).toBe(true);
    expect(state.asked).toEqual(['box=all', 'box=all']);
    release();
    await letterRow('b');
    expect(button().disabled).toBe(false);
  });

  it('offers the next page again when it could not be read', async () => {
    const second = `box=all&before=${encodeURIComponent('2026|a')}`;
    state.pages['box=all'] = { letters: [row('a')], next: '2026|a' };
    state.pages[second] = { letters: [row('b')], next: null };
    let broken = true;
    apiFetchMock.mockImplementation(async (path) => (path.endsWith(second) && broken ? new Response('', { status: 502 }) : serve(path)));
    open('/contacts?view=mail');
    await letterRow('a');
    fireEvent.click(document.querySelector('[data-letters-more]')!);
    await screen.findByText('暂时读不到列表，先显示上次读到的内容。');
    expect(document.querySelector<HTMLButtonElement>('[data-letters-more]')!.disabled).toBe(false);
    broken = false;
    fireEvent.click(document.querySelector('[data-letters-more]')!);
    await letterRow('b');
    expect(document.querySelectorAll('[data-letter]')).toHaveLength(2);
  });

  it('asks again by itself while it is open, because a letter of a friend has no event', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open('/contacts?view=mail');
    await waitFor(() => expect(state.asked).toHaveLength(1));
    state.pages['box=all'] = { letters: [row('new')], next: null };
    await vi.advanceTimersByTimeAsync(15_000);
    await letterRow('new');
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
    const strange = (id: string) => row(id, { box: 'strangers', reason: 'avibe', who: { kind: 'stranger', id: null, name: null, address: 'li@acme' } });
    state.more = 1;
    state.pages['box=all'] = { letters: [strange('s'), row('a'), strange('older')], next: null };
    state.pages['box=strangers&like=s'] = { letters: [strange('s'), strange('older')], next: null, of: 'li@acme' };
    open('/contacts?view=mail');
    fireEvent.click(await letterRow('s'));
    // Back names the list, whichever box the letter lies in.
    expect((await screen.findByRole('button', { name: '邮件' })).textContent).toBe('邮件');
    expect(screen.queryByText('陌生人的来信')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '同一个地址还有 1 封。' }));
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s');
    await letterRow('older');
    expect(document.querySelectorAll('[data-letter]')).toHaveLength(2);
    expect(screen.getByText('仅看：li@acme')).toBeTruthy();
    expect(document.querySelector('[data-letters-tab]')).toBeNull();
    fireEvent.click(await letterRow('older'));
    expect(await screen.findByText('whole text of older')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s&stranger=older');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s'));
    systemBack();
    expect(await screen.findByText('whole text of s')).toBeTruthy();
    systemBack();
    await waitFor(() => expect(where()).toBe('/contacts?view=mail'));
  });

  it('shows the whole tab again when the letter it was narrowed by is gone, or when he clears it', async () => {
    const strange = (id: string) => row(id, { box: 'strangers', reason: 'avibe', who: { kind: 'stranger', id: null, name: null, address: 'li@acme' } });
    state.pages['box=strangers'] = { letters: [strange('s')], next: null };
    state.pages['box=strangers&like=s'] = { letters: [strange('s')], next: null, of: 'li@acme' };
    apiFetchMock.mockImplementation(async (path) => (path.includes('like=gone') ? answer({ error: 'changed' }, 409) : serve(path)));
    open('/contacts?view=mail&tab=strangers&like=gone');
    await letterRow('s');
    expect(where()).toBe('/contacts?view=mail&tab=strangers');
    cleanup();
    open('/contacts?view=mail&tab=strangers&like=s');
    fireEvent.click(await screen.findByRole('button', { name: '清除筛选' }));
    await element('[data-letters-tab="strangers"]');
    expect(where()).toBe('/contacts?view=mail&tab=strangers');
  });

  it('in the window: another list is another step back, and other letters of it are not', async () => {
    desktop.is = true;
    const strange = (id: string) => row(id, { box: 'strangers', reason: 'avibe', who: { kind: 'stranger', id: null, name: null, address: 'li@acme' } });
    state.more = 1;
    state.pages['box=strangers'] = { letters: [strange('s'), strange('older')], next: null };
    state.pages['box=strangers&like=s'] = { ...state.pages['box=strangers'], of: 'li@acme' };
    open('/contacts?view=mail&tab=strangers');
    fireEvent.click(await letterRow('older'));
    await screen.findByText('whole text of older');
    fireEvent.click(await letterRow('s'));
    await screen.findByText('whole text of s');
    fireEvent.click(screen.getByRole('button', { name: '同一个地址还有 1 封。' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s'));
    fireEvent.click(await letterRow('older'));
    fireEvent.click(await letterRow('s'));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s&stranger=s'));
    systemBack();
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers&stranger=s'));
    systemBack();
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=strangers'));
  });

  it('keeps the letter he reads open when its list has nothing left, and the chip when nothing could be read', async () => {
    state.pages['box=junk&like=j'] = { letters: [], next: null, of: 'x@bulk.example' };
    open('/contacts?view=mail&tab=junk&like=j&letter=j');
    expect(await screen.findByText('whole text of j')).toBeTruthy();
    await waitFor(() => expect(state.asked).toContain('box=junk&like=j'));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(where()).toBe('/contacts?view=mail&tab=junk&like=j&letter=j');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=junk'));
    cleanup();
    apiFetchMock.mockImplementation(async (path) => (path.includes('like=j') ? answer({ error: 'later' }, 503) : serve(path)));
    open('/contacts?view=mail&tab=junk&like=j');
    fireEvent.click(await screen.findByRole('button', { name: '清除筛选' }));
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=junk'));
  });

  it('stays with one address when a search there finds nothing, also while the words are taken away again', async () => {
    const strange = row('s', { box: 'strangers', reason: 'avibe', who: { kind: 'stranger', id: null, name: null, address: 'li@acme' } });
    state.pages['box=strangers&like=s'] = { letters: [strange], next: null, of: 'li@acme' };
    state.pages['box=strangers&like=s&q=nothere'] = { letters: [], next: null, of: 'li@acme' };
    open('/contacts?view=mail&tab=strangers&like=s');
    await letterRow('s');
    fireEvent.change(await element('[data-letters-page] input'), { target: { value: 'nothere' } });
    expect(await screen.findByText('没有匹配的信。')).toBeTruthy();
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s');
    fireEvent.change(await element('[data-letters-page] input'), { target: { value: '' } });
    expect(screen.queryByText('没有匹配的信。')).toBeNull();
    await letterRow('s');
    expect(where()).toBe('/contacts?view=mail&tab=strangers&like=s');
  });

  it('leads from a junk letter to the card of its Avibe, whichever partner there wrote it', async () => {
    state.blocked = [{ ...friend, id: 'b1', address: 'wang@acme', name: '老李', state: 'blocked', blocked_at: '2026-12-20T00:00:00Z' }];
    state.pages['box=junk'] = { letters: [row('j', { box: 'junk', reason: 'blocked', who: { kind: 'friend', id: 'b1', name: null, address: 'li@acme' } })], next: null };
    open('/contacts?view=mail&tab=junk');
    fireEvent.click(await letterRow('j'));
    await screen.findByText('whole text of j');
    fireEvent.click(screen.getByRole('button', { name: 'li@acme' }));
    await waitFor(() => expect(where()).toContain('b1'));
  });

  it('moves between the tabs by the arrow keys, and never loses the focus when a letter is closed', async () => {
    state.pages['box=junk'] = { letters: [row('j', { box: 'junk', reason: 'scam', who: { kind: 'address', id: null, name: null, address: 'li@acme' } })], next: null };
    state.pages['box=junk&like=j'] = { ...state.pages['box=junk'], of: 'li@acme' };
    open('/contacts?view=mail');
    const all = await screen.findByRole('tab', { name: '全部' });
    all.focus();
    fireEvent.keyDown(all, { key: 'ArrowLeft' });
    await waitFor(() => expect(where()).toBe('/contacts?view=mail&tab=junk'));
    await waitFor(() => expect(document.activeElement?.getAttribute('data-letters-tab')).toBe('junk'));
    expect(screen.getByRole('tab', { name: '全部' }).tabIndex).toBe(-1);
    cleanup();
    // Narrowed there are no tabs, and the row he came by is gone with its letter.
    open('/contacts?view=mail&tab=junk&like=j');
    fireEvent.click(await letterRow('j'));
    await screen.findByText('whole text of j');
    state.pages['box=junk&like=j'] = { letters: [row('older', { box: 'junk', reason: 'scam', who: { kind: 'address', id: null, name: null, address: 'li@acme' } })], next: null, of: 'li@acme' };
    document.querySelector('[data-letter="j"]')?.removeAttribute('data-letter');
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(document.activeElement?.getAttribute('aria-label')).toBe('清除筛选'));
  });

  it('hangs a letter above the box of its partner, keeps what stood there, sends nothing, and never one of junk', async () => {
    drafts.getSessionDraft.mockResolvedValue({ text: 'half a thought' });
    drafts.setSessionDraft.mockResolvedValue({ ok: true });
    const strange = row('s', { box: 'strangers', reason: 'avibe', who: { kind: 'stranger', id: null, name: null, address: 'li@acme' } });
    state.pages['box=all'] = { letters: [row('a'), strange, row('w', { mine: true, state: 'taken' }), row('gone', { partner: { bot: 'former', name: '前任' } })], next: null };
    state.pages['box=junk'] = { letters: [row('j', { box: 'junk', reason: 'scam', who: { kind: 'address', id: null, name: null, address: 'x@bulk.example' } })], next: null };
    for (const id of ['a', 's', 'w']) {
      open('/contacts?view=mail');
      fireEvent.click(await letterRow(id));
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
    open('/contacts?view=mail&stranger=s');
    fireEvent.click(await screen.findByRole('button', { name: '和发布负责人聊这封' }));
    await waitFor(() => expect(drafts.setSessionDraft).toHaveBeenLastCalledWith('ses_release', 'typed here'));
    cleanup();
    for (const [entry, id] of [['/contacts?view=mail&tab=junk', 'j'], ['/contacts?view=mail', 'gone']]) {
      open(entry);
      fireEvent.click(await letterRow(id));
      await screen.findByText(id === 'j' ? 'whole text of j' : /whole text of/);
      if (id === 'j') expect(screen.queryByRole('button', { name: /聊这封/ })).toBeNull();
      cleanup();
    }
  });

  it('leaves out a letter whose reason or place it does not know, and never says one of ours arrived when it cannot tell', async () => {
    state.pages['box=all'] = {
      letters: [row('odd', { box: 'strangers', reason: 'something new' }), row('odd2', { box: 'elsewhere' }), row('mine', { mine: true, state: 'teleported', partner: { bot: 'release', name: 'release' } })], next: null,
    };
    open('/contacts?view=mail');
    const mine = await letterRow('mine');
    expect(mine.textContent).toContain('发布负责人');
    expect(document.querySelectorAll('[data-letter]')).toHaveLength(1);
    expect(mine.querySelector('[data-letter-state]')).toBeTruthy();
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
    ['?letter=L&sender=b1', '/contacts?view=mail&tab=junk&letter=L'],
    ['?stranger=L&sender=L&fromOlder=1', '/contacts?view=mail&tab=strangers&stranger=L'],
    ['?friend=f1&with=main', '/contacts?view=mail&friend=f1&with=main&of=f1&by=main'],
    ['?friend=f1&with=main&at=L', '/contacts?view=mail&friend=f1&with=main&of=f1&by=main&read=L'],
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
    expect(mailPath(read('?view=mail&tab=junk&like=L&letter=M')!)).toBe('/contacts?view=mail&tab=junk&like=L&letter=M');
    expect(mailPath(read('?view=mail&like=L')!)).toBe('/contacts?view=mail');
    expect(mailPath(read('?view=mail&tab=junk&friend=f1&like=L')!)).toBe('/contacts?view=mail&tab=junk&friend=f1');
  });

  it.each(['', '?view=requests', '?friend=f1', '?sent=s1', '?blocked=b1'])('%s is something else', (search) => {
    expect(read(search)).toBeNull();
  });
});
