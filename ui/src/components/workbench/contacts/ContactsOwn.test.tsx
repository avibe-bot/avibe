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
import type { OwnAvibe, OwnAvibeAsk } from '@/components/workbench/letters/friendsApi';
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
              instanceRole: capabilities.is_instance_owner ? 'owner' : capabilities.can_manage_instance ? 'member' : 'viewer',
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

function start(
  initial: Parameters<typeof createFakeFriendsServer>[0] extends { initial?: infer I } ? I : never,
  options: Parameters<typeof renderContacts>[0] = {},
) {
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
    // On top of 「我的实例」, which is there for it alone.
    expect((await found('[data-contacts-kind="own"]')).querySelector('[data-contact-question="ask-attic"]')).toBeTruthy();
    expect(await screen.findAllByText('有 1 件等你决定。')).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: '不是我的' }));
    await waitFor(() => expect(at()).toBe('/contacts?blocked=out-attic'));
    expect(answers()).toEqual([{ id: 'ask-attic', answer: 'not_mine' }]);
    expect(await screen.findByText('它在你的账号里，说明可能有别人登录了你的账号。')).toBeTruthy();
    expect(screen.getByRole('link', { name: '去看账号里的 Avibe' }).getAttribute('href')).toBe('https://avibe.bot/app');
    expect(document.querySelector('[data-contact-question]')).toBeNull();
    expect(document.querySelector('[data-contact-handle="blocked:out-attic"]')!.textContent).toContain('attic');
    expect(document.body.textContent).not.toContain('main@attic');

    fireEvent.click(screen.getByRole('button', { name: '弄错了，是我的' }));
    await waitFor(() => expect(at()).toBe('/contacts'));
    expect(answers()[1]).toEqual({ id: 'out-attic', answer: 'mine' });
  });

  it('keeps a friend he had added himself, and says so where he answered', async () => {
    start({ own: [{ ...STUDIO, friend: true }], own_asks: [{ ...ASK, friend: true }] });
    expect(await screen.findByText('你回答之前，它还是你的联系人。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '不是我的' }));
    expect(await screen.findByText('好，它还在你的通讯录里。')).toBeTruthy();
    expect(at()).toBe('/contacts');

    fireEvent.click(document.querySelector('[data-contact-handle="own-studio:ops"]')!.closest('button')!);
    // It leaves nothing, so the button does not say that it would.
    expect(screen.getByText('它还在通讯录里，回到「联系人」那一组。')).toBeTruthy();
    expect(document.body.textContent).not.toContain('它们的信进垃圾箱');
    fireEvent.click(screen.getByRole('button', { name: 'studio 不是我的' }));
    await waitFor(() => expect(screen.getAllByText('好，它还在你的通讯录里。')).toHaveLength(2)); // Where he answered of the other, and on this card.
    expect(document.querySelector('[data-contact-handle^="own-studio:"]')).toBeNull();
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
    const server = start({ own_asks: [ASK] });
    await screen.findByRole('button', { name: '是我的' });
    server.setRefusal('answer', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '是我的' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.getByRole('button', { name: '不是我的' })).toBeTruthy();
  });

  it('is brought into view where a notice led to it, and the others stay with it', async () => {
    const shown = vi.fn();
    Element.prototype.scrollIntoView = shown;
    start({ own_asks: [ASK, { ...ASK, id: 'ask-loft', avibe: 'loft' }] }, { initialEntry: '/contacts?ask=ask-loft' });
    await waitFor(() => expect((document.activeElement as HTMLElement).dataset.contactQuestion).toBe('ask-loft'));
    expect(shown.mock.contexts.filter((each) => (each as HTMLElement).dataset.contactQuestion)).toHaveLength(1);
    expect(document.querySelectorAll('[data-contact-question]')).toHaveLength(2);
  });

  it.each([
    [1, 1],
    [2, 0], // A read goes up to a message, and would take an earlier notice with it.
  ])('counts the notice as read by the tap on its push, where %i are unread there', async (unread, times) => {
    const markRead = vi.fn().mockResolvedValue(true);
    const inbox = { unreadBySession: { 'ses-workspace-notices': unread }, unreadLoaded: true, markRead } as unknown as InboxState;
    start({ own_asks: [ASK] }, { initialEntry: '/contacts?ask=ask-attic&msg=m-7', inbox });
    await screen.findByRole('button', { name: '是我的' });
    expect(markRead.mock.calls).toEqual(Array(times).fill(['ses-workspace-notices', 'm-7']));
  });

  it('is not there without any', async () => {
    start({});
    await screen.findByText('奶酪包');
    expect(document.querySelector('[data-contacts-kind="own"]')).toBeNull();
  });

  it('shows the owner other Avibes read-only to a Manager without answer buttons or account link, and renders Manager same_owner row/card copy', async () => {
    const managerCaps = { ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: false, can_manage_instance: true };
    const sameOwnerFriend = {
      id: 'f-same',
      address: 'helper@loft',
      avibe: 'loft',
      name: '小帮手',
      named: true,
      remark: null,
      since: '2026-12-20T09:00:00Z',
      last: null,
      state: 'friend' as const,
      key_changed: null,
      same_owner: true,
      same_owner_claim: false,
      added_by: { kind: 'owner' as const, bot: null },
      key_since: '2026-12-20T09:00:00Z',
      with: [],
    };
    const repudiatedOwn = {
      id: 'out-attic',
      avibe: 'attic',
      address: 'main@attic',
      name: null,
      at: '2026-12-24T14:00:00Z',
      was: 'own' as const,
      quiet: 0,
    };
    start(
      {
        own: [{ ...STUDIO, state: 'stopped', key_changed: { on: '2026-12-24', ask_at: null } }],
        own_asks: [ASK],
        friends: [sameOwnerFriend],
        blocked: [repudiatedOwn],
      },
      { capabilities: managerCaps },
    );

    const ownSection = await found('[data-contacts-kind="own"]');
    expect(within(ownSection).getByText('所有者的其他 Avibe')).toBeTruthy();
    expect(within(ownSection).getByText('它是不是所有者的，要由所有者自己确认。')).toBeTruthy();
    expect(within(ownSection).queryByRole('button', { name: '是我的' })).toBeNull();
    expect(within(ownSection).queryByRole('button', { name: '不是我的' })).toBeNull();
    // own_asks must not create an un-clearable waiting badge for a Manager.
    expect(document.body.textContent).not.toContain('待你确认');

    // same_owner friend row shows 「所有者的另一台」 (not 「我的另一台」) and its card uses kindOwnManager.
    const friendRow = await found('[data-contact-handle="friend:f-same"]');
    expect(friendRow.textContent).toContain('所有者的另一台');
    expect(friendRow.textContent).not.toContain('我的另一台');
    fireEvent.click(friendRow.closest('button')!);
    expect(await screen.findByText('所有者另一台 Avibe 上的伙伴')).toBeTruthy();

    // Stopped own card shows Manager copy + read-only line with zero answer buttons.
    fireEvent.click((await found('[data-contact-handle="own-studio:main"]')).closest('button')!);
    expect(await screen.findByText('所有者另一台 Avibe 上的伙伴 · studio')).toBeTruthy();
    expect(screen.getAllByText('它是不是所有者的，要由所有者自己确认。').length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByRole('button', { name: '是我的' })).toBeNull();
    expect(screen.queryByRole('button', { name: /不是我的/ })).toBeNull();

    // Repudiated own blocked card shows Manager warning without avibe.bot account button or undo button.
    fireEvent.click((await found('[data-contact-handle="blocked:out-attic"]')).closest('button')!);
    expect(await screen.findByText('所有者说过，这台不是自己的。')).toBeTruthy();
    expect(screen.getByText('它在所有者的账号里，可能有别人登录了那个账号。请告诉所有者。')).toBeTruthy();
    expect(screen.queryByRole('link', { name: '去看账号里的 Avibe' })).toBeNull();
    expect(screen.queryByRole('button', { name: '弄错了，是我的' })).toBeNull();
  });
});
