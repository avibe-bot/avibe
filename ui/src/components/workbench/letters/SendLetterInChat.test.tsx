/* @vitest-environment jsdom */
// A letter that waits for his 「发送」, as the card in the partner's chat. One yes, for exactly the words he saw, and what he sees
// afterwards is what the letter says of itself.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));

import type { WorkbenchMessage } from '@/context/ApiContext';
import { ToastProvider } from '@/context/ToastProvider';
import { MessageRow } from '@/components/workbench/ChatPage';

import SendLetterInChat from './SendLetterInChat';

const WU = { kind: 'address', id: null, name: null, address: 'wu@other.example', proven: true, known: null };
const LINE = '歪比想给 wu@other.example 发一封信：照片。等你决定。';
const state = { letter: {} as Record<string, unknown>, earlier: [] as object[], posts: [] as [string, Record<string, unknown>][], asked: 0, decide: async (): Promise<Response> => answer({ state: 'sending' }) };
const answer = (body: object, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const waits = (more: object = {}) => ({
  id: 'L', at: '2026-12-28T10:00:00Z', mine: true, who: WU, text: '可以用您的照片吗？', files: [], later: [], missing: [], more_missing: 0, cut: false,
  state: 'asks', asksWhy: 'stranger', first: true, lookalike: null, digest: 'd1', ...more,
});

function serve(path: string, init?: RequestInit): Response | Promise<Response> {
  if (path.startsWith('/api/mail/threads/thread?')) {
    state.asked += 1;
    const newest = { id: 'L', at: state.letter.at, mine: true, text: 'x', state: state.letter.state };
    return answer({
      id: 'L', subject: '照片', partner: { bot: 'main', name: '歪比', address: 'bot@studio' }, box: 'all', reason: null, deleteOn: null, unread: true, people: [WU], about: null, ours: true, count: 1,
      files: false, asks: 'L', newest, letters: [...state.earlier, state.letter], earlier: null, last: state.earlier.length ? 'came' : null, blockable: false,
    });
  }
  if (init?.method === 'POST') {
    state.posts.push([path, JSON.parse(String(init.body))]);
    if (path === '/api/mail/sending/decide') return state.decide();
    if (path === '/api/mail/friends/add') {
      state.letter = { ...state.letter, who: { ...WU, kind: 'person', id: 'p1' } };
      return answer({ id: 'p1' });
    }
    return answer({ ok: true });
  }
  return answer({ error: 'changed' }, 409);
}

let changed = () => {};
const Where = () => <span data-testid="where">{useLocation().pathname + useLocation().search}</span>;
const show = (readOnly = false) =>
  render(
    <MemoryRouter initialEntries={['/chat']}>
      <RouteSurfaceActiveContext.Provider value>
        <ApiContext.Provider value={{ connectWorkbenchEvents: (on: { onFriendsUpdated?: () => void }) => { if (on.onFriendsUpdated) changed = on.onFriendsUpdated; return () => {}; } } as unknown as ApiContextType}>
          <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
            <SendLetterInChat letterId="L" line={LINE} readOnly={readOnly} />
            <Where />
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
const press = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));
const decided = () => state.posts.filter(([path]) => path === '/api/mail/sending/decide').map(([, body]) => body);

beforeEach(async () => {
  Object.assign(state, { letter: waits(), earlier: [], posts: [], asked: 0, decide: async () => { state.letter = { ...state.letter, state: 'sending' }; return answer({ state: 'sending' }); } });
  apiFetchMock.mockImplementation(async (path, init) => serve(path, init));
  await i18n.changeLanguage('zh');
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

describe('a letter that waits, in the chat', () => {
  it('goes with his yes, for the words he saw, and says so in the place of the buttons', async () => {
    show();
    expect(await screen.findByText(/可以用您的照片吗/)).toBeTruthy();
    expect(screen.queryByRole('switch')).toBeNull();
    expect(screen.queryByText(LINE)).toBeNull();
    await press('发送');
    await screen.findByText('正在发送…');
    expect(decided()).toEqual([{ id: 'L', answer: 'send', digest: 'd1' }]);
    expect(screen.queryByRole('button', { name: '发送' })).toBeNull();
    // It was read in a chat. That is not reading the thread.
    expect(state.posts.map(([path]) => path)).not.toContain('/api/mail/threads/seen');
  });

  it('stays when he says no', async () => {
    show();
    await screen.findByRole('button', { name: '不发' });
    state.decide = async () => { state.letter = { ...state.letter, state: 'declined' }; return answer({ state: 'declined' }); };
    await press('不发');
    await screen.findByText('没有同意发，没有发');
    expect(decided()).toEqual([{ id: 'L', answer: 'decline', digest: 'd1' }]);
  });

  it.each([
    ['automatic', '你们俩已经自动来回 6 次了，要不要接着回？'],
    ['one_automatic', '这是给一封自动邮件的回信。'],
  ])('says why an answer to a machine asks him, and only what is true (%s)', async (asksWhy, words) => {
    state.letter = waits({ asksWhy, first: false });
    show();
    expect(await screen.findByText(words)).toBeTruthy();
    expect(screen.getByRole('button', { name: '发送' })).toBeTruthy();
  });

  it('sends nothing when the words are not those any more, and shows the new ones', async () => {
    show();
    state.decide = async () => { state.letter = waits({ text: '别的话', digest: 'd2' }); return answer({ error: 'changed' }, 409); };
    await press('发送');
    await screen.findByText('这封信刚才改过了，没有发出。再看一遍。');
    expect(screen.getByText(/别的话/)).toBeTruthy();
    state.decide = async () => { state.letter = { ...state.letter, state: 'sent' }; return answer({ state: 'sending' }); };
    await press('发送');
    await screen.findByText('已发出');
    expect(decided().map((body) => body.digest)).toEqual(['d1', 'd2']);
  });

  it('says that nothing was sent when the address he chose is gone, and never only "press again"', async () => {
    state.letter = waits({ froms: ['bot@studio', 'jobs@studio'] });
    show();
    fireEvent.change(await screen.findByRole('combobox'), { target: { value: 'jobs@studio' } });
    state.decide = async () => { state.letter = waits(); return answer({ error: 'not_your_address', names: ['bot'] }, 409); };
    await press('发送');
    await screen.findByText('信没有发出：jobs@studio 已经不能用了。看一眼现在从哪个地址发，再点一次。');
    expect(screen.queryByText('刚才那一下没有办成，再点一次。')).toBeNull();
    expect(decided()).toEqual([{ id: 'L', answer: 'send', digest: 'd1', from: 'jobs@studio' }]);
  });

  it('asks once however often he taps, and after a lost answer shows how it stands', async () => {
    let release = (_: Response) => {};
    state.decide = () => new Promise((resolve) => { release = resolve; });
    show();
    await press('发送');
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    fireEvent.click(screen.getByRole('button', { name: '不发' }));
    expect(decided()).toHaveLength(1);
    await act(async () => release(new Response('', { status: 502 })));
    await screen.findByText('刚才那一下没有办成，再点一次。');
    // This time it was done, and only the answer was lost: then nothing went wrong.
    state.decide = async () => { state.letter = { ...state.letter, state: 'sent' }; return new Response('', { status: 502 }); };
    await press('发送');
    await screen.findByText('已发出');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('puts the address into Contacts from here, and that sends nothing', async () => {
    show();
    await press('加进通讯录');
    await screen.findByText('已在通讯录');
    expect(state.posts).toEqual([['/api/mail/friends/add', { address: 'wu@other.example' }]]);
    expect(screen.getByRole('button', { name: '发送' })).toBeTruthy();
  });

  it('says which letter it answers, and leads to the thread', async () => {
    state.earlier = [{ ...waits(), id: 'came', mine: false, state: undefined, who: { ...WU, name: '吴' }, at: '2026-12-27T10:00:00Z', signature: null, asksWhy: undefined, text: '问一下' }];
    show();
    fireEvent.click(await screen.findByText(/回的是吴/));
    expect(screen.getByTestId('where').textContent).toBe('/contacts?view=mail&open=L');
  });

  it('is the plain line for whoever may not read letters, and nothing to press in an archived chat', async () => {
    apiFetchMock.mockImplementation(async () => answer({ error: 'owner' }, 403));
    show();
    await waitFor(() => expect(apiFetchMock).toHaveBeenCalled());
    expect(screen.getByText(LINE)).toBeTruthy();
    cleanup();
    apiFetchMock.mockImplementation(async (path, init) => serve(path, init));
    show(true);
    expect(((await screen.findByRole('button', { name: '发送' })) as HTMLButtonElement).disabled).toBe(true);
  });

  it('says how it went as the letter has it, whoever decided it and wherever', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    show();
    await screen.findByRole('button', { name: '发送' });
    // He sent it on his other device. This card still stands open.
    state.letter = { ...state.letter, state: 'sent' };
    act(() => changed());
    await vi.advanceTimersByTimeAsync(10_000);
    await screen.findByText('已发出');
    expect(screen.queryByRole('button', { name: '发送' })).toBeNull();
    expect(apiFetchMock.mock.calls.every(([path]) => !path.includes('/thread?') || path.endsWith('?id=L&alone=1'))).toBe(true);
  });

  it('says that nobody knows when neither the answer nor what stands there now could be read', async () => {
    show();
    await screen.findByRole('button', { name: '发送' });
    apiFetchMock.mockImplementation(async () => new Response('', { status: 502 }));
    await press('发送');
    await screen.findByText('没有收到回应，不知道有没有生效。', undefined, { timeout: 8000 });
    expect(screen.queryByText('刚才那一下没有办成，再点一次。')).toBeNull();
  }, 15_000);

  it('never says that a letter waits which is gone', async () => {
    apiFetchMock.mockImplementation(async () => answer({ error: 'changed' }, 409));
    show();
    expect(await screen.findByText('这封信已经不在了。')).toBeTruthy();
    expect(screen.queryByText(LINE)).toBeNull();
  });

  it('adds an address once, however often he taps', async () => {
    show();
    const add = await screen.findByRole('button', { name: '加进通讯录' });
    fireEvent.click(add);
    fireEvent.click(add);
    await screen.findByText('已在通讯录');
    expect(state.posts).toHaveLength(1);
  });

  it('shows the subject and the address the letter itself goes out with, not those of its thread', async () => {
    state.letter = waits({ subject: '另一件事', otherSubject: true, from: 'office@studio' });
    show();
    expect(await screen.findByText('另一件事')).toBeTruthy();
    expect(screen.getByText('office@studio')).toBeTruthy();
    expect(screen.queryByText('照片')).toBeNull();
    expect(screen.queryByText('bot@studio')).toBeNull();
  });

  describe('to an Avibe that is no friend', () => {
    const BOB = { kind: 'stranger', id: null, name: null, address: 'bob@two', proven: true, known: null };
    beforeEach(() => { state.letter = waits({ who: BOB, text: '一箱多少钱？\n我们要十箱。' }); });

    it('has the same two answers, and none that could not do what it says', async () => {
      show();
      expect(await screen.findByRole('button', { name: '发送' })).toBeTruthy();
      expect(screen.getByRole('button', { name: '不发' })).toBeTruthy();
      expect(screen.getByText('bob@two')).toBeTruthy();
      expect(screen.getByText('这个地址不在通讯录里，以前也没有通过信。')).toBeTruthy();
      expect(screen.getByText(/我们要十箱/)).toBeTruthy();
      expect(screen.queryByRole('button', { name: '加进通讯录' })).toBeNull();
    });

    it('is on its way like every letter there once he has let it go, and never asks again', async () => {
      show();
      state.decide = async () => { state.letter = { ...state.letter, state: undefined, asksWhy: undefined, delivery: { state: 'waiting', reason: null, uncertain: false } }; return answer({ state: 'sending' }); };
      await press('发送');
      await waitFor(() => expect(document.querySelector('[data-letter-delivery="waiting"]')?.textContent).toBeTruthy());
      expect(decided()).toEqual([{ id: 'L', answer: 'send', digest: 'd1' }]);
      expect(screen.queryByRole('button', { name: '发送' })).toBeNull();
      expect(screen.queryByText('等你发送')).toBeNull();
    });

    it('looks again by itself how far it got, until that is known', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      state.letter = { ...state.letter, state: undefined, asksWhy: undefined, delivery: { state: 'waiting', reason: null, uncertain: false } };
      show();
      await waitFor(() => expect(document.querySelector('[data-letter-delivery="waiting"]')).toBeTruthy());
      state.letter = { ...state.letter, delivery: { state: 'failed', reason: 'rate_limited', uncertain: false } };
      await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });
      // Nobody is told that it may have arrived: it surely did not go.
      await waitFor(() => expect(document.querySelector('[data-letter-delivery="notSent"]')).toBeTruthy());
      const asked = state.asked;
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(state.asked).toBe(asked);
    });

    it('does not say that somebody is not in Contacts who has become a friend', async () => {
      state.letter = waits({ who: { ...BOB, kind: 'friend', id: null } });
      show();
      expect(await screen.findByRole('button', { name: '发送' })).toBeTruthy();
      expect(screen.queryByText(/不在通讯录里/)).toBeNull();
    });
  });

  it('stands where the message that names it stands', () => {
    const message = { id: 'm1', type: 'result', author: 'agent', source: 'agent', text: LINE, metadata: { mail_send: 'L' }, content: {}, created_at: '2026-12-28T10:00:00Z' } as unknown as WorkbenchMessage;
    render(<ToastProvider><MemoryRouter><MessageRow message={message} agentDisplayName="歪比" messageFontSize={14} /></MemoryRouter></ToastProvider>);
    // Before its letter is read, the line of the message; never both.
    expect(screen.getAllByText(LINE)).toHaveLength(1);
    expect(document.querySelector('[data-message-id="m1"] .vr-markdown')).toBeNull();
  });
});
