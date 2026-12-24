/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { createFakeFriendsServer } from '@/lib/__fixtures__/friendsServer';
import { createFakePartnerMailboxServer } from '@/lib/__fixtures__/partnerMailboxServer';
import type { WorkbenchEventHandlers } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';
import { settingsOverlayOriginFromState } from '@/lib/settingsOverlay';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

let mockIsDesktop = true;
vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => mockIsDesktop,
}));

let capturedEventHandlers: WorkbenchEventHandlers[] = [];

import { FIND_DEBOUNCE_MS } from './AddFriendDialog';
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
    handle: 'product',
    display_name: '产品伙伴',
    avatar: { kind: 'emoji', emoji: '🧭', hue: 200 },
    role: '统筹产品体验',
    agent_name: 'product',
    session_id: 'ses_product',
    builtin: false,
    hide_details: true,
    line: '看通讯录设计稿',
    line_set_at: '2026-12-24T14:50:00Z',
  },
];

function LocationSpy() {
  const location = useLocation();
  const origin = settingsOverlayOriginFromState(location.state);
  return (
    <div
      data-testid="location-spy"
      data-path={location.pathname}
      data-return-to={origin?.location.pathname ?? ''}
    />
  );
}

function renderContacts(options: {
  initialEntry?: string;
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  isDesktop?: boolean;
} = {}) {
  mockIsDesktop = options.isDesktop ?? true;
  const capabilities = options.capabilities ?? OWNER_INSTANCE_CAPABILITIES;
  const letters = options.letters ?? true;

  const api = {
    getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 2, problem: 0 } }),
    getBotCard: vi.fn().mockImplementation(async (handle: string) => ({
      bot: BOTS.find((b) => b.handle === handle) ?? BOTS[0],
      when: null,
      waits: { total: 0, items: [] },
      running_sessions: 1,
    })),
    connectWorkbenchEvents: vi.fn((handlers: WorkbenchEventHandlers) => {
      capturedEventHandlers.push(handlers);
      return () => {
        capturedEventHandlers = capturedEventHandlers.filter((h) => h !== handlers);
      };
    }),
  } as unknown as ApiContextType;

  const botsState: BotsState = {
    bots: BOTS,
    loaded: true,
    listed: true,
    rosterReadOrder: 1,
    limit: { count: 1, max: 10 },
    mainUnavailable: null,
    botForHandle: (h) => BOTS.find((b) => b.handle === h),
    botForSession: (s) => BOTS.find((b) => b.session_id === s),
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
              <Routes>
                <Route path="/contacts" element={<ContactsPage />} />
                <Route path="/contacts/:handle" element={<ContactsPage />} />
                <Route path="/settings/*" element={<div />} />
              </Routes>
              <LocationSpy />
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
}

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  apiFetchMock.mockReset();
  capturedEventHandlers = [];
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('ContactsPage Friends slice', () => {
  it('draws nothing of Friends and sends zero /api/mail/* requests when letters is false or reader is non-owner', async () => {
    renderContacts({ letters: false });
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.queryByText('好友申请')).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();

    cleanup();
    renderContacts({
      letters: true,
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();
  });

  it('handles debounced 500ms find (discarding stale query), known -> 打开它, and add with name + note', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      selfAvibe: 'studio',
      sameOwnerByAvibe: { studio2: true },
      unknownAvibes: ['harbr'],
      initial: {
        friends: [
          {
            id: 'fr_harbor',
            avibe: 'harbor',
            address: 'qa@harbor',
            name: 'Harbor QA',
            named: true,
            remark: null,
            since: '2026-12-10T09:00:00Z',
            key_since: '2026-12-10T09:00:00Z',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [],
            last: null,
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    const addrInput = within(dialog).getByLabelText('对方给你的地址');
    const submitBtn = () => within(dialog).getByRole('button', { name: /加为好友|打开它/ });

    // 1. Stale lookup for `qa@harbr` paused, user keeps typing `qa@studio2` -> stale refusal discarded.
    const slowNotFound = server.pauseNext('find');
    fireEvent.change(addrInput, { target: { value: 'qa@harbr' } });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
    });
    await slowNotFound.entered;

    fireEvent.change(addrInput, { target: { value: 'qa@studio2' } });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });
    // Release stale lookup AFTER newer lookup settled.
    await act(async () => {
      slowNotFound.release();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText(/这是你的另一台 Avibe/)).toBeTruthy();
    expect(within(dialog).queryByText(/没有 harbr/)).toBeNull();
    expect((submitBtn() as HTMLButtonElement).disabled).toBe(false);

    // 2. Known friend flips button to 「打开它」 and opens its card directly.
    fireEvent.change(addrInput, { target: { value: 'qa@harbor' } });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText('它已经在通讯录里：Harbor QA。')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: '打开它' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Harbor QA' })).toBeTruthy();

    // 3. Reopen dialog and add `books@nimbus` with custom name + note -> opens sent card.
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog2 = screen.getByRole('dialog');
    fireEvent.change(within(dialog2).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog2).getByText(/nimbus 查到了/)).toBeTruthy();
    fireEvent.change(within(dialog2).getByLabelText('你怎么称呼它'), {
      target: { value: 'Nimbus 财务' },
    });
    fireEvent.change(within(dialog2).getByLabelText('说一句话（可以不写）'), {
      target: { value: '对接月度账单' },
    });
    await act(async () => {
      fireEvent.click(within(dialog2).getByRole('button', { name: '加为好友' }));
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Nimbus 财务' })).toBeTruthy();
    expect(screen.getByText('对方同意以后，两边才能写信。')).toBeTruthy();
  });

  it('renders plain-text stranger notes, request-only 拉黑 -> 已拉黑 -> 取消拉黑, friend edit sheet, own Avibe without 不再是好友, and partner dealings', async () => {
    const server = createFakeFriendsServer({
      initial: {
        friends: [
          {
            id: 'fr_harbor',
            avibe: 'harbor',
            address: 'qa@harbor',
            name: 'Harbor QA',
            named: true,
            remark: '发版把关',
            since: '2026-12-10T09:00:00Z',
            key_since: '2026-11-28T09:00:00Z',
            added_by: { kind: 'them', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [{ bot: 'product', name: '产品伙伴', letters: 6, last: '2026-12-24T14:55:00Z' }],
            last: '2026-12-24T14:55:00Z',
          },
          {
            id: 'fr_own',
            avibe: 'studio2',
            address: 'main@studio2',
            name: '歪比',
            named: false,
            remark: null,
            since: '2026-12-01T09:00:00Z',
            key_since: '2026-12-01T09:00:00Z',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: true,
            same_owner_claim: true,
            with: [],
            last: null,
          },
        ],
        requests: [
          {
            id: 'req_spam',
            avibe: 'bulk',
            address: 'deals@bulk',
            name: 'Promo',
            wants: 'main',
            wants_name: '奶酪包',
            note: 'Visit https://evil.example [click](https://evil.example)',
            at: '2026-12-24T14:00:00Z',
            same_owner_claim: false,
            warning: null,
            key_changed_on: null,
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderContacts({ letters: true });
    await waitFor(() => expect(screen.getByText('好友申请')).toBeTruthy());

    // 1. Open Friend Requests: stranger note is plain text with ZERO anchor links.
    fireEvent.click(screen.getByRole('button', { name: /好友申请/ }));
    const noteBox = await screen.findByText(/https:\/\/evil\.example/);
    expect(noteBox.closest('a')).toBeNull();
    expect(noteBox.querySelector('a')).toBeNull();

    // 2. Request-only 拉黑 asks once, moves entry to grey 「已拉黑」 section, then 取消拉黑 removes it.
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    expect(screen.getByText(/拉黑 deals@bulk？/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));

    await waitFor(() => expect(screen.getByText('已拉黑')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /Promo/ }));
    expect(screen.getByRole('button', { name: '取消拉黑' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    await waitFor(() => expect(screen.queryByText('已拉黑')).toBeNull());

    // 3. Open own second Avibe friend: shows 「我的另一台」 and omits 「不再是好友」 (Product 04:29 ruling).
    fireEvent.click(screen.getByRole('button', { name: /歪比/ }));
    expect(screen.getByText('它在做什么、在等什么，只有那台 Avibe 知道。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '改名字和备注' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '不再是好友' })).toBeNull();
    expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();

    // 4. Open outside friend Harbor QA: shows dealings, key_since, added_by.them, edit sheet, and 不再是好友 (no 拉黑).
    fireEvent.click(screen.getByRole('button', { name: /Harbor QA/ }));
    expect(screen.getByText('谁在和它来往')).toBeTruthy();
    expect(screen.getByText(/对方来加、你同意的/)).toBeTruthy();
    expect(screen.getByText(/起没有变过/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '不再是好友' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();

    // Open 「改名字和备注」 sheet: save disabled until changed, footnote matches exact copy, saves & closes.
    fireEvent.click(screen.getByRole('button', { name: '改名字和备注' }));
    const editDialog = screen.getByRole('dialog');
    expect(within(editDialog).getByText('只在你这台 Avibe 上，对方不知道。')).toBeTruthy();
    const saveBtn = within(editDialog).getByRole('button', { name: '存' }) as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(true);

    fireEvent.change(within(editDialog).getByLabelText('备注（可以不写）'), {
      target: { value: '每周五同步发版' },
    });
    expect(saveBtn.disabled).toBe(false);
    fireEvent.click(saveBtn);

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('每周五同步发版')).toBeTruthy();

    // 5. Clicking partner row inside 「谁在和它来往」 opens that partner's card, which shows 「在和谁来往」!
    const dealingBtn = document.querySelector('[data-contact-handle="dealing:product"]')?.closest('button');
    expect(dealingBtn).toBeTruthy();
    fireEvent.click(dealingBtn!);
    await waitFor(() => expect(screen.getByText('在和谁来往')).toBeTruthy());
    expect(screen.getByText(/qa@harbor · 6 封信/)).toBeTruthy();
  });

  it('carries settingsOverlayContinuationState when navigating to Settings from PartnerMailbox on both desktop and phone', async () => {
    const friendsServer = createFakeFriendsServer({ initial: { friends: [] } });
    const mailboxServer = createFakePartnerMailboxServer({
      available: false,
      reason: 'not_paired',
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const m = await mailboxServer.handleRequest(path, init);
      if (m) return m;
      return (await friendsServer.handleRequest(path, init))!;
    });

    // Desktop check
    renderContacts({ initialEntry: '/contacts/main', letters: true, isDesktop: true });
    const openBtn = await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(openBtn);
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('link', { name: '去配对' }));
    await waitFor(() => {
      const spy = screen.getByTestId('location-spy');
      expect(spy.getAttribute('data-path')).toMatch(/^\/settings/);
      expect(spy.getAttribute('data-return-to')).toBe('/contacts/main');
    });

    // Phone check
    cleanup();
    renderContacts({ initialEntry: '/contacts/main', letters: true, isDesktop: false });
    const openBtnPhone = await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(openBtnPhone);
    const dialogPhone = await screen.findByRole('dialog');
    fireEvent.click(within(dialogPhone).getByRole('link', { name: '去配对' }));
    await waitFor(() => {
      const spy = screen.getByTestId('location-spy');
      expect(spy.getAttribute('data-path')).toMatch(/^\/settings/);
      expect(spy.getAttribute('data-return-to')).toBe('/contacts/main');
    });
  });

  it('follows one unified id when an open sent request becomes a friend, renders removed proposal partner name, scene warningOtherAvibe, date-free changed-key notice, and find no_own_mailbox', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: {
        requests: [
          {
            id: 'req_warn',
            avibe: 'north',
            address: 'ops@north',
            name: 'Harbor Ops',
            wants: 'main',
            note: 'Re-adding from new host',
            at: '2026-12-24T13:00:00Z',
            same_owner_claim: false,
            warning: { kind: 'other_avibe', friend: 'ops@harbor' },
            key_changed_on: '2026-12-23T12:00:00Z',
          },
        ],
        proposals: [
          {
            id: 'prop_removed',
            bot: 'retired_partner',
            bot_name: '老伙伴',
            address: 'desk@atlas',
            reason: '工单协作',
            at: '2026-12-24T14:00:00Z',
            session: null,
          },
        ],
        sent: [
          {
            id: 'ship_42',
            avibe: 'atlas',
            address: 'desk@atlas',
            name: 'Atlas 客服',
            named: true,
            note: '对接售后',
            at: '2026-12-24T14:20:00Z',
            by: { kind: 'owner', bot: null },
            state: 'waiting',
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    // 1. Open Friend Requests: removed partner name from proposal (`name` beside `bot`),
    // warningOtherAvibe with avibe part after `@`, and date-free changed-key notice.
    fireEvent.click(screen.getByRole('button', { name: /好友申请/ }));
    expect(screen.getByText('老伙伴想加 desk@atlas')).toBeTruthy();
    expect(screen.getByText('这不是你的好友 harbor，是另一台现在用这个名字的 Avibe。')).toBeTruthy();
    expect(screen.getByText('它的钥匙和你以前认识的不一样了。先用别的办法问问它的主人。')).toBeTruthy();
    expect(screen.queryByText(/2026|12月23|Dec 23/)).toBeNull();

    // 2. Open sent request `ship_42`, then promote `ship_42` from `sent` to `friends` with the SAME id:
    // the open card stays open and changes seamlessly into FriendCardView!
    fireEvent.click(screen.getByRole('button', { name: /Atlas 客服/ }));
    expect(screen.getByRole('button', { name: '撤回申请' })).toBeTruthy();

    server.setState({
      sent: [],
      friends: [
        {
          id: 'ship_42',
          avibe: 'atlas',
          address: 'desk@atlas',
          name: 'Atlas 客服',
          named: true,
          remark: null,
          since: '2026-12-24T15:00:00Z',
          key_since: '2026-12-24T15:00:00Z',
          added_by: { kind: 'owner', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner: false,
          same_owner_claim: false,
          with: [],
          last: null,
        },
      ],
    });
    await act(async () => {
      for (const h of capturedEventHandlers) h.onFriendsUpdated?.();
      vi.advanceTimersByTime(5_000);
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('button', { name: '不再是好友' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '改名字和备注' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '撤回申请' })).toBeNull();

    // 3. `find` returning `no_own_mailbox` surfaces the refusal and disables submit.
    server.setOwnMailboxOpen(false);
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText('先给一位伙伴开通邮箱。')).toBeTruthy();
    expect((within(dialog).getByRole('button', { name: '加为好友' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('scopes changed-key confirmation per sent request and keeps another open card intact when a pending removal completes', async () => {
    const server = createFakeFriendsServer({
      keyChangedByTarget: { 'hello@meadow': '2026-12-22T00:00:00Z' },
      initial: {
        friends: [
          {
            id: 'fr_a',
            avibe: 'harbor',
            address: 'qa@harbor',
            name: 'Friend A',
            named: true,
            remark: null,
            since: '2026-12-10T09:00:00Z',
            key_since: '2026-12-10T09:00:00Z',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [],
            last: null,
          },
          {
            id: 'fr_b',
            avibe: 'nimbus',
            address: 'books@nimbus',
            name: 'Friend B',
            named: true,
            remark: null,
            since: '2026-12-11T09:00:00Z',
            key_since: '2026-12-11T09:00:00Z',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [],
            last: null,
          },
        ],
        sent: [
          {
            id: 'sent_a',
            avibe: 'meadow',
            address: 'hello@meadow',
            name: 'Meadow',
            named: true,
            note: '',
            at: '2026-11-10T10:00:00Z',
            by: { kind: 'owner', bot: null },
            state: 'no_answer',
          },
          {
            id: 'sent_b',
            avibe: 'cedar',
            address: 'team@cedar',
            name: 'Cedar',
            named: true,
            note: '',
            at: '2026-12-24T14:00:00Z',
            by: { kind: 'owner', bot: null },
            state: 'waiting',
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderContacts({ letters: true, isDesktop: true });
    await waitFor(() => expect(screen.getByText('Meadow')).toBeTruthy());

    // 1. Trigger changed-key confirmation on sent_a, then switch to sent_b: confirm banner must NOT carry over.
    fireEvent.click(screen.getByRole('button', { name: /Meadow/ }));
    fireEvent.click(screen.getByRole('button', { name: '再发一次' }));
    expect(await screen.findByRole('button', { name: '确认发送' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Cedar/ }));
    expect(screen.queryByRole('button', { name: '确认发送' })).toBeNull();
    expect(screen.getByText('对方同意以后，两边才能写信。')).toBeTruthy();

    // 2. Start removing Friend A (paused), switch to Friend B and open B's edit dialog;
    // releasing A's removal must NOT close B's card or unmount B's edit dialog.
    const heldRemove = server.pauseNext('remove');
    fireEvent.click(screen.getByRole('button', { name: /Friend A/ }));
    fireEvent.click(screen.getByRole('button', { name: '不再是好友' }));
    await heldRemove.entered;

    fireEvent.click(screen.getByRole('button', { name: /Friend B/ }));
    fireEvent.click(screen.getByRole('button', { name: '改名字和备注' }));
    const editDialog = screen.getByRole('dialog');
    fireEvent.change(within(editDialog).getByLabelText('备注（可以不写）'), {
      target: { value: 'Unsaved draft' },
    });

    await act(async () => {
      heldRemove.release();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(server.getState().friends.map((f) => f.id)).toEqual(['fr_b']));
    const stillOpenDialog = screen.getByRole('dialog');
    expect((within(stillOpenDialog).getByLabelText('名字') as HTMLInputElement).value).toBe('Friend B');
    expect((within(stillOpenDialog).getByLabelText('备注（可以不写）') as HTMLInputElement).value).toBe('Unsaved draft');
  });

  it('discards stale add-friend confirmation when the dialog is closed or reopened for another address', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      keyChangedByTarget: { 'team@cedar': '2026-12-22T00:00:00Z' },
      initial: { friends: [] },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), {
      target: { value: 'team@cedar' },
    });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });

    // Pause addFriend for team@cedar, close dialog, reopen and type books@nimbus, then release cedar's `confirm`.
    const heldAdd = server.pauseNext('add');
    fireEvent.click(within(dialog).getByRole('button', { name: '加为好友' }));
    await heldAdd.entered;

    // Close and reopen the dialog while cedar's add is still in flight.
    fireEvent.keyDown(dialog, { key: 'Escape' });
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog2 = screen.getByRole('dialog');
    fireEvent.change(within(dialog2).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(FIND_DEBOUNCE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });

    await act(async () => {
      heldAdd.release();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    // Stale confirm for team@cedar MUST NOT appear on books@nimbus!
    expect(within(dialog2).queryByRole('button', { name: '仍然发送' })).toBeNull();
    expect(within(dialog2).getByRole('button', { name: '加为好友' })).toBeTruthy();
  });
});
