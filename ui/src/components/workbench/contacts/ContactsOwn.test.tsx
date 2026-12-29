/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { createFakeFriendsServer } from '@/lib/__fixtures__/friendsServer';
import { createFakePartnerMailboxServer } from '@/lib/__fixtures__/partnerMailboxServer';
import type { BotCardAddress, WorkbenchEventHandlers } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
import type { FriendSender, OwnAvibe, OwnAvibeAsk } from '@/components/workbench/letters/friendsApi';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

const copyTextMock = vi.hoisted(() => vi.fn<(text: string) => Promise<boolean>>());
vi.mock('@/lib/utils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/utils')>();
  return {
    ...actual,
    copyTextToClipboard: (text: string) => copyTextMock(text),
  };
});

let mockIsDesktop = true;
vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => mockIsDesktop,
}));

let capturedEventHandlers: WorkbenchEventHandlers[] = [];

import { ContactsPage } from './ContactsPage';

const BOTS: Bot[] = [
  {
    handle: 'main',
    display_name: '奶酪包',
    avatar: { kind: 'mascot' },
    role: '主伙伴',
    agent_name: 'vibey',
    session_id: 'ses_main',
    builtin: true,
    hide_details: true,
    line: '在整理项目状态',
    line_set_at: '2026-12-24T14:55:00Z',
  },
  {
    handle: 'release',
    display_name: '发布负责人',
    avatar: { kind: 'emoji', emoji: '🚀', hue: 262 },
    role: '发版验收',
    agent_name: 'release',
    session_id: 'ses_release',
    builtin: false,
    hide_details: true,
    line: '在等主干流水线',
    line_set_at: '2026-12-24T14:40:00Z',
  },
];

function LocationSpy() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <div data-testid="location-spy" data-path={`${location.pathname}${location.search}`}>
      <button type="button" data-testid="sys-back" onClick={() => navigate(-1)} />
    </div>
  );
}

function renderContacts(options: {
  initialEntry?: string;
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  isDesktop?: boolean;
  bots?: Bot[];
  cardAddressesByHandle?: Record<string, BotCardAddress[]>;
  inbox?: InboxState;
} = {}) {
  mockIsDesktop = options.isDesktop ?? true;
  const capabilities = options.capabilities ?? OWNER_INSTANCE_CAPABILITIES;
  const letters = options.letters ?? true;
  const activeBots = options.bots ?? BOTS;

  const api = {
    getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 2, problem: 0 } }),
    getBotCard: vi.fn().mockImplementation(async (handle: string) => ({
      handle,
      session_id: `ses_${handle}`,
      when: null,
      waits: [],
      wait_count: 0,
      running_count: 0,
      ...(options.cardAddressesByHandle?.[handle]
        ? { addresses: options.cardAddressesByHandle[handle] }
        : {}),
    })),
    connectWorkbenchEvents: vi.fn((handlers: WorkbenchEventHandlers) => {
      capturedEventHandlers.push(handlers);
      return () => {
        capturedEventHandlers = capturedEventHandlers.filter((h) => h !== handlers);
      };
    }),
  } as unknown as ApiContextType;

  const botsState: BotsState = {
    bots: activeBots,
    loaded: true,
    listed: true,
    rosterReadOrder: 1,
    limit: { count: 1, max: 10 },
    mainUnavailable: null,
    botForHandle: (h) => activeBots.find((b) => b.handle === h),
    botForSession: (s) => activeBots.find((b) => b.session_id === s),
    displayName: (b) => b.display_name || b.handle,
    holdOrder: () => () => {},
    refresh: vi.fn().mockResolvedValue(undefined),
  };

  return render(
    <MemoryRouter initialEntries={[options.initialEntry ?? '/contacts']}>
      <RouteSurfaceActiveContext.Provider value={true}>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: false,
              instanceKind: 'personal',
              instanceRole: capabilities.is_instance_owner ? 'owner' : 'viewer',
              capabilities,
              letters,
            }}
          >
            <BotsContext.Provider value={botsState}>
              <WorkbenchInboxContext.Provider value={options.inbox}>
                <Routes>
                  <Route path="/contacts" element={<ContactsPage />} />
                  <Route path="/contacts/:handle" element={<ContactsPage />} />
                </Routes>
              </WorkbenchInboxContext.Provider>
              <LocationSpy />
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
}

function wireServers(
  friendsServer: ReturnType<typeof createFakeFriendsServer>,
  mailboxServer: ReturnType<typeof createFakePartnerMailboxServer>,
) {
  apiFetchMock.mockImplementation(async (path, init) => {
    const m = await mailboxServer.handleRequest(path, init);
    if (m) return m;
    const f = await friendsServer.handleRequest(path, init);
    if (f) return f;
    throw new Error(`Unhandled fetch in test: ${path}`);
  });
}

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  apiFetchMock.mockReset();
  copyTextMock.mockReset().mockResolvedValue(true);
  capturedEventHandlers = [];
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const DEALING = { bot: 'release', name: '发布负责人', letters: 3, last: '2026-12-24T14:00:00Z' };
const STUDIO: OwnAvibe = {
  id: 'own-studio', avibe: 'studio', since: '2026-12-20T09:00:00Z', last: '2026-12-24T14:00:00Z', state: 'friend', key_changed: null, friend: false,
  names: [
    { name: 'main', display: '小助手', last: null, with: [] },
    { name: 'ops', display: null, last: DEALING.last, with: [DEALING] },
  ],
};
const ASK: OwnAvibeAsk = { id: 'ask-attic', avibe: 'attic', at: '2026-12-24T14:00:00Z', said_by: null, new_key: false, friend: false };

function start(initial: { own?: OwnAvibe[]; own_asks?: OwnAvibeAsk[] }, options: Parameters<typeof renderContacts>[0] = {}) {
  const server = createFakeFriendsServer({ initial });
  wireServers(server, createFakePartnerMailboxServer());
  renderContacts(options);
  return server;
}
const found = (selector: string) =>
  waitFor(() => {
    const element = document.querySelector<HTMLElement>(selector);
    if (!element) throw new Error(`${selector} is not there`);
    return element;
  });
const at = () => screen.getByTestId('location-spy').dataset.path;
const asked = (path: string) => apiFetchMock.mock.calls.filter(([called]) => called.startsWith(path));
const answers = () => asked('/api/mail/friends/own').map(([, init]) => JSON.parse(String(init?.body)));

describe('「我的实例」', () => {
  it('has a row for each partner there, the newest dealings first, and each opens its own card and letters', async () => {
    start({ own: [STUDIO] });
    const section = await found('[data-contacts-kind="own"]');
    expect(within(section).getByText('我的实例')).toBeTruthy();
    const rows = [...section.querySelectorAll('[data-contact-handle]')];
    expect(rows.map((row) => row.getAttribute('data-contact-handle'))).toEqual(['own-studio:ops', 'own-studio:main']);
    expect(rows[0].textContent).toMatch(/ops ?studio/);
    expect(rows[0].textContent).not.toContain('@');
    expect(rows[1].textContent).toContain('小助手');
    expect(rows[1].textContent).not.toContain('刚');

    fireEvent.click(rows[1].closest('button')!);
    expect(at()).toBe('/contacts?friend=own-studio&name=main');
    expect(screen.getByText('你另一台 Avibe 上的伙伴 · studio')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '更多操作' })).toBeNull();

    fireEvent.click(rows[0].closest('button')!);
    expect(at()).toBe('/contacts?friend=own-studio&name=ops');
    fireEvent.click(screen.getByText('发布负责人', { selector: '[data-contact-handle^="dealing"] *, [data-contacts-detail] *' }));
    await waitFor(() => expect(at()).toBe('/contacts?view=mail&friend=own-studio&name=ops&with=release'));
    await waitFor(() => expect(asked('/api/mail/threads?').at(-1)![0]).toBe('/api/mail/threads?box=all&card=own-studio&name=ops&bot=release'));
  });

  it('gets a name and a remark of his, each partner its own, and nothing else of that Avibe', async () => {
    start({ own: [STUDIO] }, { initialEntry: '/contacts?friend=own-studio&name=main' });
    fireEvent.click(await screen.findByRole('button', { name: '改名字和备注' }));
    const [name, remark] = within(await screen.findByRole('dialog')).getAllByRole('textbox') as HTMLInputElement[];
    expect([name.value, name.placeholder]).toEqual(['', '小助手']);
    fireEvent.change(name, { target: { value: '公司那台' } });
    fireEvent.change(remark, { target: { value: '大屏幕那台' } });
    fireEvent.click(screen.getByRole('button', { name: '存' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(asked('/api/mail/friends/edit').map(([, init]) => JSON.parse(String(init?.body)))).toEqual([{ id: 'own-studio', partner: 'main', name: '公司那台', remark: '大屏幕那台' }]);
    expect(screen.getByRole('heading', { name: '公司那台' })).toBeTruthy();
    expect(screen.getByText('大屏幕那台')).toBeTruthy();
    const rows = document.querySelector('[data-contacts-kind="own"]')!;
    expect(rows.querySelector('[data-contact-handle="own-studio:main"]')!.textContent).toMatch(/公司那台.*studio/);
    expect(rows.querySelector('[data-contact-handle="own-studio:ops"]')!.textContent).toMatch(/ops ?studio/);
  });

  it.each([
    ['its own name and its Avibe, for many have the same one', undefined, '小助手 · studio'],
    ['his name alone', '公司那台', '公司那台'],
  ])('stands over its letters under %s', async (_, called, head) => {
    start({ own: [{ ...STUDIO, names: [{ ...STUDIO.names[0], called }, STUDIO.names[1]] }] }, { initialEntry: '/contacts?view=mail&friend=own-studio&name=main' });
    expect(await screen.findByText(head)).toBeTruthy();
  });

  it('stands on the card of the partner here that writes with one of them, and leads to those letters', async () => {
    start({ own: [STUDIO] }, { initialEntry: '/contacts/release' });
    const row = await found('[data-contact-handle="partner-dealing:own-studio:ops"]');
    fireEvent.click(row.closest('button')!);
    expect(at()).toBe('/contacts?view=mail&friend=own-studio&name=ops&with=release');
  });

  it('asks once, counts the question, and 「不是我的」 leads to the card that says what followed and takes it back', async () => {
    start({ own_asks: [ASK] });
    fireEvent.click((await found('[data-contacts-door="requests"]')).closest('button')!);
    expect(await screen.findAllByText('有 1 件等你决定。')).toHaveLength(2); // Under the title of the page too.
    fireEvent.click(screen.getByRole('button', { name: '不是我的' }));
    await waitFor(() => expect(at()).toBe('/contacts?blocked=out-attic'));
    expect(answers()).toEqual([{ id: 'ask-attic', answer: 'not_mine' }]);
    expect(await screen.findByText('它在你的账号里，说明可能有别人登录了你的账号。')).toBeTruthy();
    expect(screen.getByRole('link', { name: '去看账号里的 Avibe' }).getAttribute('href')).toBe('https://avibe.bot/app');
    expect(document.querySelector('[data-contacts-door="requests"]')).toBeNull();
    expect(document.querySelector('[data-contact-handle="blocked:out-attic"]')!.textContent).toContain('attic');
    expect(document.body.textContent).not.toContain('main@attic');

    fireEvent.click(screen.getByRole('button', { name: '弄错了，是我的' }));
    await waitFor(() => expect(at()).toBe('/contacts'));
    expect(answers()[1]).toEqual({ id: 'out-attic', answer: 'mine' });
  });

  it('keeps a friend he had added himself, and says so where he answered', async () => {
    start({ own: [{ ...STUDIO, friend: true }], own_asks: [{ ...ASK, friend: true }] }, { initialEntry: '/contacts?view=requests' });
    expect(await screen.findByText('你回答之前，它还是你的好友。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '不是我的' }));
    expect(await screen.findByText('好，它还是你的好友。')).toBeTruthy();
    expect(at()).toBe('/contacts?view=requests');

    fireEvent.click(document.querySelector('[data-contact-handle="own-studio:ops"]')!.closest('button')!);
    // It leaves nothing, so the button does not say that it would.
    expect(screen.getByText('它还是你的好友，回到「我的好友」里。')).toBeTruthy();
    expect(document.body.textContent).not.toContain('它们的信进垃圾箱');
    fireEvent.click(screen.getByRole('button', { name: 'studio 不是我的' }));
    expect(await screen.findByText('好，它还是你的好友。')).toBeTruthy();
    expect(document.querySelector('[data-contacts-kind="own"]')).toBeNull();
    expect(document.querySelector('[data-contact-handle="friend:own-studio"]')).toBeTruthy();
  });

  it('asks again on the card where the key changed', async () => {
    start({ own: [{ ...STUDIO, state: 'stopped', key_changed: { on: '2026-12-24', ask_at: null } }] }, { initialEntry: '/contacts?friend=own-studio&name=gone' });
    expect(await screen.findByText(/这台的钥匙换了/)).toBeTruthy();
    // A name it no longer tells of: its first partner.
    expect(document.body.textContent).toContain('main@studio');
    expect(screen.getAllByRole('button', { name: /不是我的/ })).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: '是我的' }));
    await waitFor(() => expect(at()).toBe('/contacts'));
    expect(answers()).toEqual([{ id: 'own-studio', answer: 'mine' }]);
  });

  it('says it on the card too where the answer did not come through', async () => {
    const server = start({ own: [{ ...STUDIO, state: 'stopped', key_changed: { on: '2026-12-24', ask_at: null } }] }, { initialEntry: '/contacts?friend=own-studio&name=main' });
    const mine = await screen.findByRole('button', { name: '是我的' });
    const before = screen.getAllByRole('alert').length; // The notice about the key.
    server.setRefusal('answer', { error: 'later' });
    fireEvent.click(mine);
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(before + 1));
  });

  it('says why where the answer did not come through, and keeps the question', async () => {
    const server = start({ own_asks: [ASK] }, { initialEntry: '/contacts?view=requests' });
    await screen.findByRole('button', { name: '是我的' });
    server.setRefusal('answer', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '是我的' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.getByRole('button', { name: '不是我的' })).toBeTruthy();
  });

  it('is brought into view where a notice led to it, and the others stay with it', async () => {
    const shown = vi.fn();
    Element.prototype.scrollIntoView = shown;
    start({ own_asks: [ASK, { ...ASK, id: 'ask-loft', avibe: 'loft' }] }, { initialEntry: '/contacts?view=requests&request=ask-loft' });
    await waitFor(() => expect((document.activeElement as HTMLElement).dataset.ownAskId).toBe('ask-loft'));
    expect(shown).toHaveBeenCalledTimes(1);
    expect(document.querySelectorAll('[data-own-ask-id]')).toHaveLength(2);
  });

  it.each([
    [1, 1],
    [2, 0], // A read goes up to a message, and would take an earlier notice with it.
  ])('counts the notice as read by the tap on its push, where %i are unread there', async (unread, times) => {
    const markRead = vi.fn().mockResolvedValue(true);
    const inbox = { unreadBySession: { 'ses-workspace-notices': unread }, unreadLoaded: true, markRead } as unknown as InboxState;
    start({ own_asks: [ASK] }, { initialEntry: '/contacts?view=requests&request=ask-attic&msg=m-7', inbox });
    await screen.findByRole('button', { name: '是我的' });
    expect(markRead.mock.calls).toEqual(Array(times).fill(['ses-workspace-notices', 'm-7']));
  });

  it('is not there without any', async () => {
    start({});
    await screen.findByText('奶酪包');
    expect(document.querySelector('[data-contacts-kind="own"]')).toBeNull();
  });
});

describe('「加为好友」 says who asks', () => {
  const PM = { bot: 'main', address: 'pm@alex' };
  const DESK = { bot: 'release', address: 'desk@alex' };
  const open = async (senders: FriendSender[]) => {
    const server = createFakeFriendsServer({ initial: { senders } });
    wireServers(server, createFakePartnerMailboxServer());
    renderContacts();
    fireEvent.click(await screen.findByRole('button', { name: '添加' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), { target: { value: 'qa@harbor' } });
    return dialog;
  };
  const send = async (dialog: HTMLElement) => {
    const button = within(dialog).getByRole('button', { name: '发送申请' }) as HTMLButtonElement;
    await waitFor(() => expect(button.disabled).toBe(false), { timeout: 3000 });
    fireEvent.click(button);
    await waitFor(() => expect(asked('/api/mail/friends/add')).toHaveLength(1));
    return JSON.parse(String(asked('/api/mail/friends/add')[0][1]?.body));
  };

  it('with one address as a line, and nothing to choose', async () => {
    const dialog = await open([PM]);
    expect(within(dialog).getByText('从 pm@alex 发出')).toBeTruthy();
    expect(within(dialog).queryByRole('combobox')).toBeNull();
    expect(await send(dialog)).toMatchObject({ address: 'qa@harbor', from: 'main' });
  });

  it('says the address of now after a mailbox has changed on the page', async () => {
    const server = createFakeFriendsServer({ initial: { senders: [PM] } });
    wireServers(server, createFakePartnerMailboxServer());
    renderContacts();
    await waitFor(() => expect(asked('/api/mail/friends').length).toBeGreaterThan(0));
    // He gives the partner another default sending address, and opens a second mailbox. Nothing of the friends has changed.
    server.setState({ senders: [{ ...PM, address: 'chanpin@alex' }, DESK] }, { notify: false });
    for (const handlers of capturedEventHandlers) handlers.onMailboxesUpdated?.();
    fireEvent.click(await screen.findByRole('button', { name: '添加' }));
    expect(await within(await screen.findByRole('dialog')).findByText('从 chanpin@alex 发出', {}, { timeout: 7000 })).toBeTruthy();
  }, 10_000);

  it('with more the line itself opens the list, the main partner first', async () => {
    const dialog = await open([PM, DESK]);
    const list = within(dialog).getByRole('combobox', { name: '谁来发' }) as HTMLSelectElement;
    expect([...list.options].map((option) => option.text)).toEqual(['奶酪包 · pm@alex', '发布负责人 · desk@alex']);
    expect(list.value).toBe('main');
    fireEvent.change(list, { target: { value: 'release' } });
    expect(within(dialog).getByText('从 desk@alex 发出')).toBeTruthy();
    expect(await send(dialog)).toMatchObject({ from: 'release' });
  });
});
