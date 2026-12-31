/* @vitest-environment jsdom */
// The labels in 通讯录, through the page: given on a card, shown on a row, and one narrows the list.

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { createFakeFriendsServer } from '@/lib/__fixtures__/friendsServer';
import { createFakePartnerMailboxServer } from '@/lib/__fixtures__/partnerMailboxServer';
import type { Bot } from '@/lib/bots';
import type { ContactLabelsChange } from '@/lib/contactLabels';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import type { LetterFriend, OwnAvibe } from '@/components/workbench/letters/friendsApi';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));
vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => true }));

import { ContactsPage } from './ContactsPage';

const [EARLY, LATER] = ['2026-12-20T09:00:00Z', '2026-12-21T09:00:00Z'];
const partner = (handle: string, name: string, labels?: Record<string, string>): Bot => ({
  handle, display_name: name, avatar: null, role: '', agent_name: handle, session_id: `ses_${handle}`, builtin: handle === 'main', hide_details: true, ...(labels ? { labels } : {}),
});
const friend = (id: string, name: string, labels?: Record<string, string>): LetterFriend => ({
  id, avibe: 'harbor', address: `${id}@harbor`, name, named: true, since: EARLY, added_by: { kind: 'owner', bot: null }, state: 'friend',
  key_changed: null, same_owner: false, same_owner_claim: false, with: [], last: null, ...(labels ? { labels } : {}),
});
const STUDIO: OwnAvibe = {
  id: 'studio', avibe: 'studio', since: EARLY, last: null, state: 'friend', key_changed: null, friend: false,
  names: [{ name: 'ops', display: '运维', last: null, with: [] }],
};

function open(path: string, { bots = [partner('main', '奶酪包'), partner('release', '发布负责人')], friends = [] as LetterFriend[], own = [] as OwnAvibe[], manages = true } = {}) {
  const server = createFakeFriendsServer({ initial: { friends, own } });
  const boxes = createFakePartnerMailboxServer();
  const sent: { labels: ContactLabelsChange }[] = [];
  apiFetchMock.mockImplementation(async (url, init) => {
    if (url.endsWith('/friends/edit')) sent.push(JSON.parse(String(init?.body)));
    const answer = (await boxes.handleRequest(url, init)) ?? (await server.handleRequest(url, init));
    if (!answer) throw new Error(`Unhandled fetch in test: ${url}`);
    return answer;
  });
  const updateBot = vi.fn(async (handle: string, { labels }: { labels: ContactLabelsChange }): Promise<Bot> => (
    { ...bots.find((bot) => bot.handle === handle)!, labels: Object.fromEntries(labels.give.map((word) => [word, LATER])) }
  ));
  const api = {
    updateBot,
    getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 0, problem: 0 } }),
    getBotCard: vi.fn(async (handle: string) => ({ handle, session_id: `ses_${handle}`, when: null, waits: [], wait_count: 0, running_count: 0 })),
    connectWorkbenchEvents: () => () => {},
  } as unknown as ApiContextType;
  const state = {
    bots, loaded: true, listed: true, rosterReadOrder: 0, limit: null, statusBySession: {},
    botForHandle: (handle: string) => bots.find((bot) => bot.handle === handle), botForSession: () => undefined,
    displayName: (bot: Bot) => bot.display_name, holdOrder: () => () => {}, refresh: async () => {}, afterWrite: async () => {},
  } as unknown as BotsState;
  const capabilities = manages ? OWNER_INSTANCE_CAPABILITIES : { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true };
  render(
    <MemoryRouter initialEntries={[path]}>
      <RouteSurfaceActiveContext.Provider value={true}>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: manages ? 'owner' : 'viewer', capabilities, letters: true }}>
            <BotsContext.Provider value={state}>
              <Routes>
                <Route path="/contacts" element={<ContactsPage />} />
                <Route path="/contacts/:handle" element={<ContactsPage />} />
              </Routes>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
  return { server, sent, updateBot };
}

const row = (key: string) => document.querySelector<HTMLElement>(`[data-contact-handle="${key}"]`);
const words = (root: ParentNode | null | undefined, selector: string) => [...(root?.querySelectorAll(selector) ?? [])].map((each) => each.textContent);
const onRow = (key: string) => words(row(key), '[data-row-labels] > span');
const strip = () => words(document, '[data-label-strip] button');
const onCard = () => words(document, '[data-card-labels] > span');
const sheet = () => screen.getByRole('dialog');
const inSheet = (word: string) => sheet().querySelector<HTMLElement>(`[data-sheet-label="${word}"]`)!;
const openSheet = async () => {
  await waitFor(() => expect(document.querySelector('[data-card-labels-edit]')).toBeTruthy());
  fireEvent.click(document.querySelector('[data-card-labels-edit]')!);
};
const type = (word: string) => {
  fireEvent.change(within(sheet()).getByRole('textbox'), { target: { value: word } });
  fireEvent.click(within(sheet()).getByRole('button', { name: '添加' }));
};

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  apiFetchMock.mockReset();
});
afterEach(cleanup);

describe('labels in 通讯录', () => {
  it('draws nothing of them while there is none', async () => {
    open('/contacts', { friends: [friend('li', '李')] });
    await waitFor(() => expect(row('friend:li')).toBeTruthy());
    expect(document.querySelector('[data-label-strip], [data-row-labels]')).toBeNull();
  });

  it('shows them in the order he made them and narrows to those who carry one, in their kinds', async () => {
    open('/contacts', {
      bots: [partner('main', '奶酪包'), partner('release', '发布负责人', { 发版: EARLY })],
      friends: [friend('li', '李', { 客户: LATER, 发版: LATER }), friend('wu', '吴', { 客户: LATER })],
    });
    await waitFor(() => expect(strip()).toEqual(['发版', '客户']));
    expect([onRow('main'), onRow('release'), onRow('friend:li'), onRow('friend:wu')]).toEqual([[], ['发版'], ['发版', '客户'], ['客户']]);
    const press = (word: string) => fireEvent.click(document.querySelector(`[data-label="${word}"]`)!);
    press('发版');
    expect([row('main'), row('friend:wu')]).toEqual([null, null]);
    expect([onRow('release'), onRow('friend:li')]).toEqual([[], ['客户']]);
    press('客户');
    expect(row('release')).toBeNull();
    press('客户');
    expect(['main', 'release', 'friend:li', 'friend:wu'].every(row)).toBe(true);
  });

  it('gives and takes on a contact at the tap, and a new word below', async () => {
    const { sent } = open('/contacts?friend=li', { friends: [friend('li', '李', { 发版: EARLY }), friend('wu', '吴', { VIP: LATER })] });
    await openSheet();
    expect(within(sheet()).getByText('只在你这台 Avibe 上：伙伴看得到，对方看不到。')).toBeTruthy();
    expect([inSheet('发版'), inSheet('VIP')].map((each) => each.getAttribute('aria-pressed'))).toEqual(['true', 'false']);
    fireEvent.click(inSheet('VIP'));
    expect(onCard()).toEqual(['发版', 'VIP']);
    await waitFor(() => expect(sent.at(-1)).toEqual({ id: 'li', labels: { give: ['VIP'], take: [] } }));
    type('  朋友 ');
    expect(onCard()).toEqual(['发版', 'VIP', '朋友']);
    await waitFor(() => expect(sent.at(-1)).toEqual({ id: 'li', labels: { give: ['朋友'], take: [] } }));
    // In other letters it is the one there is, and he has it: nothing to send.
    type('vip');
    await act(async () => {});
    expect(sent).toHaveLength(2);
    expect(onRow('friend:li')).toEqual(['发版', 'VIP', '朋友']);
  });

  it('keeps one in reach that he has just taken from the last who had it, until the sheet is closed', async () => {
    const { sent } = open('/contacts?friend=li', { friends: [friend('li', '李', { 发版: EARLY })] });
    await openSheet();
    fireEvent.click(inSheet('发版'));
    expect(strip()).toEqual([]);
    expect(inSheet('发版').getAttribute('aria-pressed')).toBe('false');
    await waitFor(() => expect(sent).toHaveLength(1));
    fireEvent.click(inSheet('发版'));
    await waitFor(() => expect(sent.at(-1)!.labels).toEqual({ give: ['发版'], take: [] }));
    expect(strip()).toEqual(['发版']);
  });

  it('lets the last of quick taps stand', async () => {
    const { updateBot } = open('/contacts/release');
    const answers: ((bot: Bot) => void)[] = [];
    updateBot.mockImplementation(() => new Promise<Bot>((resolve) => { answers.push(resolve); }));
    await openSheet();
    type('发版');
    fireEvent.click(inSheet('发版'));
    fireEvent.click(inSheet('发版'));
    fireEvent.click(inSheet('发版'));
    expect(updateBot).toHaveBeenCalledTimes(1);
    await act(async () => answers[0](partner('release', '发布负责人', { 发版: LATER })));
    expect(onCard()).toEqual([]);
    expect(updateBot.mock.calls.map(([, change]) => change.labels)).toEqual([{ give: ['发版'], take: [] }, { give: [], take: ['发版'] }]);
    await act(async () => answers[1](partner('release', '发布负责人')));
    expect([onCard(), strip()]).toEqual([[], []]);
  });

  it('gives one to a partner here, and to one on another Avibe of his under its name', async () => {
    const { updateBot } = open('/contacts/release');
    await openSheet();
    expect(within(sheet()).queryByText(/对方看不到/)).toBeNull();
    type('发版');
    await waitFor(() => expect(updateBot).toHaveBeenCalledWith('release', { labels: { give: ['发版'], take: [] } }));
    // The list was read before the answer: what the server answered stands.
    await act(async () => {});
    expect([onCard(), onRow('release')]).toEqual([['发版'], ['发版']]);
    cleanup();
    const { sent } = open('/contacts?friend=studio&name=ops', { own: [STUDIO] });
    await openSheet();
    type('发版');
    await waitFor(() => expect(sent).toEqual([{ id: 'studio', partner: 'ops', labels: { give: ['发版'], take: [] } }]));
    expect(onRow('studio:ops')).toEqual(['发版']);
  });

  it('takes a word that every object answers to for a word, and two spaces for one', async () => {
    const { sent } = open('/contacts?friend=li', { friends: [friend('li', '李'), friend('wu', '吴', { 'a b': EARLY })] });
    await openSheet();
    type('constructor');
    expect([strip(), onRow('friend:li'), onRow('friend:wu'), onRow('main')]).toEqual([['a b', 'constructor'], ['constructor'], ['a b'], []]);
    type('a  b');
    await waitFor(() => expect(sent.map(({ labels }) => labels.give)).toEqual([['constructor'], ['a b']]));
    fireEvent.click(inSheet('constructor'));
    await waitFor(() => expect(sent.at(-1)!.labels).toEqual({ give: [], take: ['constructor'] }));
    expect([strip(), onCard()]).toEqual([['a b'], ['a b']]);
  });

  it('takes back what was not kept and says so', async () => {
    const { updateBot } = open('/contacts/release');
    updateBot.mockRejectedValue(new Error('no'));
    await openSheet();
    type('发版');
    expect(onCard()).toEqual(['发版']);
    expect((await within(sheet()).findByRole('alert')).textContent).toBe('没有存上，再试一次。');
    expect(onCard()).toEqual([]);
  });

  it('offers nothing to who only reads', async () => {
    open('/contacts/release', { manages: false });
    await waitFor(() => expect(screen.getByRole('heading', { name: '发布负责人' })).toBeTruthy());
    expect(document.querySelector('[data-card-labels]')).toBeNull();
  });
});
