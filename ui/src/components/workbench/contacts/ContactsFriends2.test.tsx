/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { createFakeFriendsServer, type FakeQuietLetter } from '@/lib/__fixtures__/friendsServer';
import { createFakePartnerMailboxServer } from '@/lib/__fixtures__/partnerMailboxServer';
import type { BotCardAddress, WorkbenchEventHandlers } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  DENIED_INSTANCE_CAPABILITIES,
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
  return <div data-testid="location-spy" data-path={`${location.pathname}${location.search}`} />;
}

function renderContacts(options: {
  initialEntry?: string;
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  isDesktop?: boolean;
  bots?: Bot[];
  cardAddressesByHandle?: Record<string, BotCardAddress[]>;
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
              <Routes>
                <Route path="/contacts" element={<ContactsPage />} />
                <Route path="/contacts/:handle" element={<ContactsPage />} />
              </Routes>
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

describe('Contacts Letters next pages (friend block, quiet mail, read-only addresses)', () => {
  it('supports friend-card 拉黑 with confirmation & Escape, transitions open card to blocked with quiet row & unblock back to friend, and omits 拉黑 on own second Avibe', async () => {
    const friendsServer = createFakeFriendsServer({
      initial: {
        friends: [
          {
            id: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar Ops',
            named: true,
            remark: null,
            since: '2026-12-20T09:00:00Z',
            key_since: '2026-12-10',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [],
            last: null,
          },
          {
            id: 'fr_own',
            avibe: 'studio2',
            address: 'main@studio2',
            name: '歪比',
            named: false,
            remark: null,
            since: '2026-12-01T09:00:00Z',
            key_since: '2026-12-01',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: true,
            same_owner_claim: true,
            with: [],
            last: null,
          },
        ],
        quietLetters: [
          {
            id: 'ql_1',
            senderId: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar Ops',
            to: { bot: 'release', name: '发布负责人' },
            at: '2026-12-24T14:40:00Z',
            verified: true,
            first: true,
            subject: 'Release check',
            text: 'See https://evil.example <img src="x" />',
            gone_on: '2027-01-23',
          },
        ],
      },
    });
    const mailboxServer = createFakePartnerMailboxServer({
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'release', open: true, names: [{ name: 'release', note: '', writes_from: true, since: '2026-12-01T00:00:00Z', closed_at: null, back_until: null, returns: true }] }],
    });
    wireServers(friendsServer, mailboxServer);

    renderContacts({ letters: true, isDesktop: true });
    await waitFor(() => expect(screen.getByText('Cedar Ops')).toBeTruthy());

    // 1. Own second Avibe has NO 「拉黑」 button.
    fireEvent.click(screen.getByRole('button', { name: /歪比/ }));
    expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();

    // 2. Outside friend card shows agreement date (`since`) and 「拉黑」 button.
    fireEvent.click(screen.getByRole('button', { name: /Cedar Ops/ }));
    expect(screen.getByText(/20.*你加的/)).toBeTruthy();
    const blockBtn = screen.getByRole('button', { name: '拉黑' });
    fireEvent.click(blockBtn);
    expect(screen.getByText('拉黑 Cedar Ops？它的信以后都不提醒，对方不会知道。')).toBeTruthy();

    // Escape dismisses confirmation without blocking.
    fireEvent.keyDown(screen.getByRole('region'), { key: 'Escape' });
    expect(screen.queryByText(/它的信以后都不提醒/)).toBeNull();

    // Confirm block -> open card seamlessly follows unified id to BlockedCardView (was: 'friend')!
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    await waitFor(() => expect(screen.getByText('你的伙伴给它写信，它的回信也不提醒。')).toBeTruthy());
    expect(screen.getByText('它的信，在不提醒的信里')).toBeTruthy();
    expect(screen.getByRole('button', { name: '取消拉黑' })).toBeTruthy();

    // 3. Unblock blocked friend -> restores back to FriendCardView under the same id!
    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '不再是好友' })).toBeTruthy());
    expect(screen.getByRole('button', { name: '拉黑' })).toBeTruthy();
  });

  it('handles 不提醒的信 row visibility, progressive 加载更多, failed retry retention, plain-text letter framing, late letter drop, 交给伙伴 truth, and phone Back + focus return', async () => {
    const manyLetters: FakeQuietLetter[] = Array.from({ length: 22 }, (_, i) => ({
      id: `ql_${i + 1}`,
      senderId: `fr_blk_${i + 1}`,
      avibe: `host${i + 1}`,
      address: `sender${i + 1}@host${i + 1}`,
      name: `Sender ${i + 1}`,
      to: { bot: i === 0 ? 'release' : 'main', name: i === 0 ? '发布负责人' : '奶酪包' },
      at: `2026-12-24T14:${String(59 - i).padStart(2, '0')}:00Z`,
      verified: true,
      first: i === 0,
      subject: `Subject ${i + 1}`,
      text: `Plain body with https://evil.example and [link](https://evil.example) and <img src="https://evil.example/x.png">`,
      gone_on: '2027-01-23',
    }));
    const friendsServer = createFakeFriendsServer({
      initial: {
        blocked: manyLetters.map((l) => ({
          id: l.senderId,
          avibe: l.avibe,
          address: l.address,
          name: l.name,
          at: '2026-12-20T10:00:00Z',
          was: 'friend' as const,
          quiet: 1,
        })),
        quietLetters: manyLetters,
      },
    });
    const mailboxServer = createFakePartnerMailboxServer({
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'release', open: true, names: [{ name: 'release', note: '', writes_from: true, since: '2026-12-01T00:00:00Z', closed_at: null, back_until: null, returns: true }] }],
    });
    wireServers(friendsServer, mailboxServer);

    renderContacts({ letters: true, isDesktop: false });
    const quietDoor = await screen.findByRole('button', { name: /不提醒的信/ });
    expect(quietDoor.textContent).toContain('22');

    // Open 不提醒的信: first 20 senders shown + 「加载更多」 (never numbered pages).
    fireEvent.click(quietDoor);
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="fr_blk_1"]')).toBeTruthy());
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_21"]')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_21"]')).toBeTruthy();
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_22"]')).toBeTruthy();

    // Failed retry forgets nothing: queue `later` on quiet read, trigger event refresh -> senders stay visible!
    friendsServer.queueRefusal('quiet', { error: 'later' });
    await act(async () => {
      for (const h of capturedEventHandlers) h.onFriendsUpdated?.();
      await Promise.resolve();
    });
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_1"]')).toBeTruthy();

    // Open Sender 1's letter: verify plain-text frame (ZERO <a> links, ZERO <img> tags!).
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_blk_1"]')!);
    const bodyEl = await screen.findByText(/https:\/\/evil\.example/);
    const frame = bodyEl.closest('[data-quiet-letter-frame]')!;
    expect(frame.querySelector('a')).toBeNull();
    expect(frame.querySelector('img')).toBeNull();
    expect(screen.getByText('你拉黑的好友 · 第一封信 · 地址经过验证。')).toBeTruthy();
    expect(screen.getByText(/什么都不做：/)).toBeTruthy();

    // Hand over failure on network drop -> truthful uncertain message!
    apiFetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    fireEvent.click(screen.getByRole('button', { name: '交给发布负责人' }));
    expect(await screen.findByText('没有收到回应，不知道有没有交给发布负责人。')).toBeTruthy();

    // Hand over when server says `no_partner` (disagrees with stale roster) -> button disables & explains why!
    friendsServer.setPartnerRemoved('release', true);
    fireEvent.click(screen.getByRole('button', { name: '交给发布负责人' }));
    expect(await screen.findByText('发布负责人已经不是伙伴了，不能交给它。')).toBeTruthy();
    expect((screen.getByRole('button', { name: '交给发布负责人' }) as HTMLButtonElement).disabled).toBe(true);

    // Back from letter -> returns to 不提醒的信; Back again -> returns to Contacts list.
    fireEvent.click(screen.getByRole('button', { name: '不提醒的信' }));
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="fr_blk_2"]')).toBeTruthy());

    // Open Sender 2's letter and successfully hand over to 奶酪包 -> truthful confirmation shown!
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_blk_2"]')!);
    await screen.findByRole('button', { name: '交给奶酪包' });
    fireEvent.click(screen.getByRole('button', { name: '交给奶酪包' }));
    expect(await screen.findByText('已交给奶酪包，会像平时一样提醒它。')).toBeTruthy();

    // Return to 不提醒的信, then back to Contacts list.
    fireEvent.click(screen.getAllByRole('button', { name: '不提醒的信' })[0]);
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts?view=quiet'));
    fireEvent.click(screen.getByRole('button', { name: '通讯录' }));
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts'));
  });

  it('drops a late letter response when the user leaves the letter before it resolves, and never draws unread quiet box as empty', async () => {
    const friendsServer = createFakeFriendsServer({
      initial: {
        quietLetters: [
          {
            id: 'ql_a',
            senderId: 'fr_a',
            avibe: 'alpha',
            address: 'a@alpha',
            name: 'Alpha',
            to: { bot: 'main', name: '奶酪包' },
            at: '2026-12-24T14:50:00Z',
            verified: true,
            first: false,
            subject: 'Alpha Subject',
            text: 'Alpha Body',
            gone_on: '2027-01-23',
          },
        ],
      },
    });
    const mailboxServer = createFakePartnerMailboxServer({
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'main', open: true, names: [{ name: 'main', note: '', writes_from: true, since: '2026-12-01T00:00:00Z', closed_at: null, back_until: null, returns: true }] }],
    });
    wireServers(friendsServer, mailboxServer);

    // 1. Unread error on quiet box NEVER says 「这里没有信。」.
    friendsServer.setRefusal('quiet', { error: 'later' });
    renderContacts({ initialEntry: '/contacts?view=quiet', letters: true });
    expect(await screen.findByText('暂时读不到不提醒的信，稍后再试。')).toBeTruthy();
    expect(screen.queryByText('这里没有信。')).toBeNull();
    friendsServer.setRefusal('quiet', null);

    // 2. Pause letter fetch for ql_a, navigate back to quiet box, then release ql_a -> stays on quiet box!
    cleanup();
    const heldLetter = friendsServer.pauseNext('letter');
    renderContacts({ initialEntry: '/contacts?letter=ql_a', letters: true });
    await heldLetter.entered;
    fireEvent.click(screen.getByRole('button', { name: '不提醒的信' }));
    await waitFor(() => expect(screen.getByText('Alpha')).toBeTruthy());
    await act(async () => {
      heldLetter.release();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByText('Alpha Body')).toBeNull();
  });

  it('shows read-only open addresses (copy & share, zero mutations, zero /api/mail/* calls) for managers/viewers when card.addresses is present, and nothing when absent', async () => {
    const viewerCaps: InstanceCapabilities = {
      ...DENIED_INSTANCE_CAPABILITIES,
      can_read_instance: true,
    };

    renderContacts({
      initialEntry: '/contacts/release',
      letters: false,
      capabilities: viewerCaps,
      cardAddressesByHandle: {
        release: [
          { address: 'release@studio', writes_from: true },
          { address: 'qa@studio', writes_from: false },
        ],
      },
    });

    expect(await screen.findByText('release@studio')).toBeTruthy();
    expect(screen.getByText('写信用这个')).toBeTruthy();
    expect(screen.getByText('qa@studio')).toBeTruthy();
    expect(screen.getByRole('button', { name: '分享地址' })).toBeTruthy();
    // Zero owner controls, zero friends/quiet UI, zero /api/mail/* calls.
    expect(screen.queryByRole('button', { name: '开通邮箱' })).toBeNull();
    expect(screen.queryByRole('button', { name: '关掉邮箱' })).toBeNull();
    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.queryByText('不提醒的信')).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();

    // Copy uses stubbed clipboard cleanly (no real clipboard touched).
    fireEvent.click(screen.getByRole('button', { name: /复制 release@studio/ }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith('release@studio'));

    // When `card.addresses` is absent (letters unreleased or no open mailbox), no 邮箱 section is drawn.
    cleanup();
    renderContacts({
      initialEntry: '/contacts/release',
      letters: false,
      capabilities: viewerCaps,
      cardAddressesByHandle: {},
    });
    await waitFor(() => expect(screen.getByRole('heading', { name: '发布负责人' })).toBeTruthy());
    expect(screen.queryByText('邮箱')).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();
  });
});
