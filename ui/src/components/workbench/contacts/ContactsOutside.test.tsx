/* @vitest-environment jsdom */
// Ordinary mail in 通讯录: strangers from outside, what was judged junk, and people with an ordinary address.
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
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
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));
vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => false }));

import { ContactsPage } from './ContactsPage';

const RELEASE = {
  handle: 'release', display_name: '发布负责人', avatar: { kind: 'emoji', emoji: '🚀', hue: 262 }, role: '', agent_name: 'release',
  session_id: 'ses_release', builtin: false, hide_details: true, line: '', line_set_at: null,
} as unknown as Bot;
const AT = '2026-12-26T01:00:00Z';
const to = [{ bot: 'release', name: '发布负责人' }];

const sender = (address: string, reason: string, outside: object | null, more: object = {}) => ({
  id: `id_${address}`, newest: `st_${address}`, avibe: address.split('@')[1], address, name: null, to, letters: 1, last: AT, reason,
  ...(outside ? { outside } : {}), ...more,
});
const person = (more: object = {}) => ({
  id: 'p1', avibe: 'acme.example', address: 'li@acme.example', name: '李工', named: true, remark: '对接发版的人', since: AT, state: 'friend',
  added_by: { kind: 'owner', bot: null }, key_changed: null, same_owner: null, outside: { proof: 'domain' }, last: AT,
  with: [{ bot: 'release', name: '发布负责人', letters: 3, last: AT }], ...more,
});

const state = { strangers: [] as object[], junk: [] as object[], friends: [] as object[], letters: {} as Record<string, object>, posts: [] as [string, object][], ordinary: true };
const answer = (body: object, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const box = (senders: object[]) => answer({ available: true, count: senders.length, senders });
/** What the server makes of such letters: each is a thread of its own. */
const thread = (s: ReturnType<typeof sender> & { outside?: { proof: string; known: boolean }; to: { bot: string | null; name: string }[] }, at: string) => ({
  id: s.newest, subject: `title of ${s.address}`, partner: { ...s.to[0], address: s.to[0].bot ? `${s.to[0].bot}@studio` : s.to[0].name }, box: at, reason: s.reason,
  deleteOn: '2027-01-25T00:00:00Z', unread: false, count: 1, files: false, asks: null,
  people: [{ kind: s.outside ? 'address' : 'stranger', id: null, address: s.address, name: s.outside?.known ? null : s.name, known: s.outside?.known ? s.name : null, proven: !s.outside || s.outside.proof === 'domain' }],
  newest: { id: s.newest, at: AT, mine: false, text: 'first words' },
});
const rows = (senders: object[], at: string) => senders.map((raw) => thread(raw as Parameters<typeof thread>[0], at));

function serve(path: string, init?: RequestInit): Response {
  const [route, query = ''] = path.split('?');
  if (init?.method === 'POST') {
    const body = JSON.parse(String(init.body)) as Record<string, string>;
    state.posts.push([route.replace('/api/mail/', ''), body]);
    if (route.endsWith('/find')) return answer({ result: 'outside', address: body.address, name: 'Lee' });
    if (route.endsWith('/add')) {
      state.friends = [person({ address: body.address, name: body.name ?? null, named: Boolean(body.name), with: [], outside: { proof: null } })];
      state.strangers = [];
      for (const [id, was] of Object.entries(state.letters)) state.letters[id] = { ...was, box: 'all', reason: null, deleteOn: null };
      return answer(state.friends[0]);
    }
    return answer({});
  }
  if (route === '/api/mail/friends') {
    return answer({ cannot_check: false, friends: state.friends, requests: [], proposals: [], sent: [], blocked: [], ...(state.ordinary ? { ordinary: true } : {}) });
  }
  if (route === '/api/mail/friends/count') return answer({ waiting: 0 });
  if (route === '/api/mail/threads') {
    const at = new URLSearchParams(query).get('box');
    return answer({ more: null, tabs: { strangers: true }, threads: at === 'junk' ? rows(state.junk, 'junk') : rows(state.strangers, 'strangers') });
  }
  if (route === '/api/mail/strangers') return box(state.strangers);
  if (route === '/api/mail/quiet') return box(state.junk);
  if (route === '/api/mail/mailboxes') return answer({ available: true, avibe: 'studio', bots: [], registering: false });
  const id = new URLSearchParams(query).get('id')!;
  return state.letters[id] ? answer(state.letters[id]) : answer({ error: 'changed' }, 409);
}
const letter = (address: string, reason: string, outside: { proof: string; known: boolean }, more: { to?: object; name?: string; blockable?: boolean; [key: string]: unknown } = {}) => {
  const id = `st_${address}`;
  const { to: partner = to[0], blockable = true, name, ...rest } = more;
  const facts = thread({ ...sender(address, reason, outside, { name }), to: [partner] } as unknown as Parameters<typeof thread>[0], reason.startsWith('outside') ? 'strangers' : 'junk');
  state.letters[id] = {
    ...facts, subject: '周五的验收', earlier: null, last: id, blockable, addable: address !== 'unknown@unknown.invalid',
    letters: [{ id, at: AT, mine: false, who: facts.people[0], text: `text of ${address}`, cut: false, files: [], later: [], missing: [], more_missing: 0, ...rest }],
  };
  return id;
};

function Spy() {
  const { pathname, search } = useLocation();
  return <i data-testid="where">{pathname + search}</i>;
}
function open(entry: string) {
  const api = {
    getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 0, problem: 0 } }),
    getBotCard: vi.fn(), connectWorkbenchEvents: vi.fn(() => () => {}),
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
              <Routes><Route path="/contacts/:handle?" element={<ContactsPage />} /></Routes>
              <Spy />
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  Object.assign(state, { strangers: [], junk: [], friends: [], letters: {}, posts: [], ordinary: true });
  apiFetchMock.mockImplementation(async (path, init) => serve(path, init));
  await i18n.changeLanguage('zh');
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

describe('ordinary mail in 通讯录', () => {
  it('says of every stranger what is proven, and adds one without asking anybody', async () => {
    state.strangers = [
      sender('no-reply@atlas.example', 'outside', { proof: 'domain', known: false }, { name: 'Atlas' }),
      sender('x@odd.example', 'outside', { proof: 'failed', known: false }),
      sender('li@acme.example', 'outside_posing', { proof: 'failed', known: true }, { name: '李工' }),
      sender('outreach@nimbus', 'avibe', null),
      sender('unknown@unknown.invalid', 'outside', { proof: 'none', known: false }),
    ];
    open('/contacts?view=strangers');
    const row = async (address: string) =>
      (await screen.findByText(`title of ${address}`)).closest<HTMLElement>('[data-thread]')!;
    expect((await row('no-reply@atlas.example')).textContent).toMatch(/Atlas.*no-reply@atlas\.example/);
    // Whoever only uses the address of somebody he knows never stands there under that name.
    const posing = await row('li@acme.example');
    expect(within(posing).getByText(/用了李工的地址，但没通过验证/).className).toContain('text-gold-ink');
    letter('no-reply@atlas.example', 'outside', { proof: 'domain', known: false });
    fireEvent.click(await row('no-reply@atlas.example'));
    fireEvent.click(await screen.findByRole('button', { name: '加进通讯录' }));
    await waitFor(() => expect(state.posts).toContainEqual(['friends/add', { address: 'no-reply@atlas.example' }]));
  });

  it('draws a letter with its files by name only, and leaves it once the writer is added', async () => {
    // A day of another year is drawn with its year, so the page stands in the year the letter came.
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(AT) });
    letter('wang@harbor.example', 'outside', { proof: 'domain', known: false }, {
      cut: true, files: [{ name: '验收清单.pdf', size: 188416 }], missing: [{ name: '大图.png', size: 5242880 }], more_missing: 2,
    });
    open('/contacts?stranger=st_wang@harbor.example');
    expect(await screen.findByText('不在通讯录里，以后来信不叫醒伙伴，也不提醒你。')).toBeTruthy();
    expect(screen.getByText('2027 年 1 月 25 日自动删除')).toBeTruthy();
    expect(document.querySelector('[data-unproven]')).toBeNull();
    expect(screen.getByText('验收清单.pdf').closest('a, button')).toBeNull();
    expect(screen.getByText('184 KB')).toBeTruthy();
    expect(document.querySelector('[data-letter-left]')!.textContent).toMatch(/大图\.png.*没带过来.*2/);
    expect(screen.getByText('这封信太长，后面的没有带过来。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
    // He goes on reading; the button says what became of it, in its place.
    expect(await screen.findByText('已在通讯录')).toBeTruthy();
    expect(state.posts).toContainEqual(['friends/add', { address: 'wang@harbor.example' }]);
  });

  it('offers nothing to press where somebody may be posing as a person he knows', async () => {
    letter('li@acme.example', 'outside_posing', { proof: 'failed', known: true }, { name: '李工', blockable: false });
    open('/contacts?stranger=st_li@acme.example');
    const facts = await waitFor(() => document.querySelector('[data-thread-status="posing"]') ?? Promise.reject(new Error('not there')));
    expect(facts.textContent).toContain('李工');
    expect(facts.className + facts.innerHTML).toContain('text-gold-ink');
    expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();
    expect(screen.queryByRole('button', { name: '加进通讯录' })).toBeNull();
  });

  it.each([
    ['outside', { proof: 'domain', known: false }, 1],
    ['outside', { proof: 'no_rule', known: false }, 1],
    ['outside_posing', { proof: 'failed', known: true }, 0],
  ])('draws the picture of a stranger, and none of somebody who may be posing: %s %o', async (reason, facts, drawn) => {
    const files = [{ name: '付款码.png', size: 900, id: 'letter_01KDHV00000000000000000000_0', width: 300, height: 300 }];
    letter('li@acme.example', reason, facts, { files, name: '李工' });
    open('/contacts?stranger=st_li@acme.example');
    await screen.findByText('周五的验收');
    expect(document.querySelectorAll('[data-letter-files] img')).toHaveLength(drawn);
    expect(screen.queryAllByRole('button', { name: '预览' })).toHaveLength(1 - drawn);
  });

  it('lets a slow reading of a letter finish while a larger file is on its way', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = letter('wang@harbor.example', 'outside', { proof: 'domain', known: false }, { later: [{ n: 0, name: '大图.jpg', size: 4_000_000, state: 'coming' }] });
    open(`/contacts?stranger=${id}`);
    await screen.findByText('正在取…');
    let reads = 0;
    let arrived!: () => void;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (!path.startsWith('/api/mail/threads/thread')) return serve(path, init);
      reads += 1;
      await new Promise<void>((resolve) => { arrived = resolve; });
      const now = state.letters[id] as { letters: object[] };
      return answer({ ...now, letters: [{ ...now.letters[0], later: [], files: [{ name: '大图.jpg', size: 4_000_000 }] }] });
    });
    await vi.advanceTimersByTimeAsync(20_000);
    expect(reads).toBe(1);
    arrived();
    await vi.waitFor(() => expect(screen.queryByText('正在取…')).toBeNull());
    vi.useRealTimers();
  });

  it('offers nothing about a mail that names no sender, and says what became of a virus', async () => {
    letter('unknown@unknown.invalid', 'outside', { proof: 'none', known: false }, { text: '', cut: true, missing: [{ name: '大图.png', size: null }], blockable: false });
    const view = open('/contacts?stranger=st_unknown@unknown.invalid');
    expect(await screen.findByText(/^信里没有能用的寄信地址，没有叫醒发布负责人。/)).toBeTruthy();
    expect(screen.getByText(/自动删除$/)).toBeTruthy();
    expect(screen.queryByText(/打不开/)).toBeNull();
    for (const name of ['拉黑', '加进通讯录']) expect(screen.queryByRole('button', { name })).toBeNull();
    view.unmount();
    letter('li+promo@acme.example', 'outside', { proof: 'failed', known: false }, { blockable: false });
    const beside = open('/contacts?stranger=st_li%2Bpromo@acme.example');
    expect(await screen.findByRole('button', { name: '加进通讯录' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();
    beside.unmount();
    letter('v@bad.example', 'virus', { proof: 'none', known: false }, { to: { bot: null, name: 'hr@studio' } });
    open('/contacts?letter=st_v@bad.example');
    expect(await screen.findByText('信里查出了病毒，附件已经去掉。也没有 hr 这个地址，可能写错了。')).toBeTruthy();
    cleanup();
    // In Contacts, but its domain proves nothing and it has woken him enough for today: never told as somebody unknown.
    letter('li@acme.example', 'outside_waits', { proof: 'no_rule', known: false }, { blockable: false });
    open('/contacts?stranger=st_li@acme.example');
    expect(await screen.findByText(/^在通讯录里，但这个域名不提供证明。/)).toBeTruthy();
    expect(screen.queryByText(/不在通讯录里/)).toBeNull();
    expect(screen.queryByRole('button', { name: '加进通讯录' })).toBeNull();
  });

  it('gives back everything of one sender that was judged junk, or the one letter he has open', async () => {
    state.junk = [
      sender('deals@bulk.example', 'advertising', { proof: 'domain', known: false }, { letters: 6 }),
      sender('v@bad.example', 'virus', { proof: 'none', known: false }),
      sender('zhao@nimbus.example', 'no_name', { proof: 'domain', known: false }, { to: [{ bot: null, name: 'hr@studio' }] }),
    ];
    const view = open('/contacts?view=quiet');
    expect(await screen.findByText(/看着像广告/)).toBeTruthy();
    expect(screen.getByText(/信里有病毒，附件已经去掉/)).toBeTruthy();
    expect(screen.getByText(/没有 hr 这个地址，可能写错了/)).toBeTruthy();
    letter('deals@bulk.example', 'advertising', { proof: 'domain', known: false });
    fireEvent.click(document.querySelector('[data-thread="st_deals@bulk.example"]')!);
    fireEvent.click(await screen.findByRole('button', { name: '这个地址的都不是垃圾' }));
    await waitFor(() => expect(state.posts).toEqual([['quiet/hand_over', { id: 'st_deals@bulk.example', all: true }]]));
    view.unmount();
    letter('help@avibe-login.example', 'scam', { proof: 'domain', known: false }, { text: 'avibe.bot/login (≠ https://avibe-login.example/a7?x=1&y=2)\nevil.example (实际打开的是 https://avibe.bot/login)' });
    open('/contacts?letter=st_help@avibe-login.example');
    expect(await screen.findByText(/^看着像骗子/)).toBeTruthy();
    // Our word about a link is an element of its own. The same sentence in the letter is only its text.
    expect([...document.querySelectorAll('[data-link-remark]')].map((el) => el.textContent)).toEqual(['(实际打开的是 https://avibe-login.example/a7?x=1&y=2)']);
    fireEvent.click(screen.getByRole('button', { name: '不是垃圾，交给发布负责人' }));
    await waitFor(() => expect(state.posts[1]).toEqual(['quiet/hand_over', { id: 'st_help@avibe-login.example', thread: true }]));
    cleanup();
    // To a partner who was removed: this one cannot be handed over, his others may be for somebody who is here.
    letter('news@bulk.example', 'advertising', { proof: 'domain', known: false }, { to: { bot: 'gone', name: '前任' } });
    open('/contacts?letter=st_news@bulk.example');
    fireEvent.click(await screen.findByRole('button', { name: '这个地址的都不是垃圾' }));
    expect(screen.queryByRole('button', { name: /^不是垃圾，交给/ })).toBeNull();
    await waitFor(() => expect(state.posts[2]).toEqual(['quiet/hand_over', { id: 'st_news@bulk.example', all: true }]));
  });

  it('has a card for such a person, with what can be proven and no key', async () => {
    state.friends = [person()];
    const view = open('/contacts?friend=p1');
    expect(await screen.findByText('外面的邮箱')).toBeTruthy();
    expect(screen.getByText('认得出是 acme.example 发的，认不出是谁写的')).toBeTruthy();
    expect(screen.queryByText('邮件钥匙')).toBeNull();
    // The rare acts stand behind ⋯ at the right end of the card's head.
    fireEvent.click(screen.getByRole('button', { name: '更多操作' }));
    expect(screen.queryByRole('button', { name: '不再是好友' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '移出通讯录' }));
    await waitFor(() => expect(state.posts).toEqual([['friends/remove', { id: 'p1' }]]));
    view.unmount();
    state.friends = [person({ outside: { proof: 'no_rule' } })];
    open('/contacts');
    expect((await screen.findByText('李工')).closest('button')!.textContent).toContain('li@acme.example');
  });

  it('adds an ordinary address in the one dialog, without a word to anybody', async () => {
    open('/contacts');
    fireEvent.click(await screen.findByRole('button', { name: /加好友|加为好友|添加/ }));
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'li@acme.example' } });
    expect(await screen.findByText('这是外面的邮箱。', undefined, { timeout: 3000 })).toBeTruthy();
    expect(screen.getByText('加进来以后，它来信会叫醒伙伴，伙伴也能直接给它写信。')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('你怎么称呼它'), { target: { value: '李工' } });
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '加进通讯录' }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/contacts?friend=p1'));
    expect(state.posts.at(-1)).toEqual(['friends/add', { address: 'li@acme.example', name: '李工' }]);
  });

  it('does not know ordinary addresses where they are not switched on', async () => {
    state.ordinary = false;
    open('/contacts');
    fireEvent.click(await screen.findByRole('button', { name: /加好友|加为好友|添加/ }));
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'li@acme.example' } });
    expect(await screen.findByText('今天只能加 Avibe 上的伙伴。', undefined, { timeout: 3000 })).toBeTruthy();
    expect(state.posts).toEqual([]);
  });
});
