/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { createFakeFriendsServer, type FakeQuietLetter } from '@/lib/__fixtures__/friendsServer';
import { createFakePartnerMailboxServer } from '@/lib/__fixtures__/partnerMailboxServer';
import { APP_SHELL_SCROLL_ID } from '@/lib/mobileProjectsListMemory';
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
  it('supports friend-card 拉黑 with keyboard focus on 取消 + Escape (#8), holds blocked friend during unblock refresh (#2), shows verified address beside name (#5), and omits 拉黑 on own second Avibe', async () => {
    const friendsServer = createFakeFriendsServer({
      initial: {
        friends: [
          {
            id: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar 运维',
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
            name: 'Cedar 运维',
            to: { bot: 'release', name: '发布负责人' },
            at: '2026-12-24T14:40:00Z',
            verified: true,
            first: true,
            subject: '',
            text: 'See https://evil.example <img src="x" />',
            gone_at: '2027-01-23T14:40:00Z',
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
    await waitFor(() => expect(screen.getByText('Cedar 运维')).toBeTruthy());

    // 1. Own second Avibe has NO 「拉黑」 button.
    fireEvent.click(screen.getByRole('button', { name: /歪比/ }));
    expect(screen.queryByRole('button', { name: '拉黑' })).toBeNull();

    // 2. Outside friend card: 拉黑 opens named region, focuses 取消 (#8), includes verified address (#5).
    fireEvent.click(screen.getByRole('button', { name: /Cedar 运维/ }));
    expect(screen.getByText(/20.*你加的/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    const confirmRegion = screen.getByRole('region', { name: /Cedar 运维 \(ops@cedar\)/ });
    expect(confirmRegion).toBeTruthy();
    const cancelBtn = screen.getByRole('button', { name: '取消' });
    expect(document.activeElement).toBe(cancelBtn);

    // Press Escape directly on the focused element -> closes confirmation & returns focus to 拉黑.
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(screen.queryByRole('region', { name: /Cedar 运维/ })).toBeNull();

    // Confirm block: 502 HTML first -> NO ANSWER copy + re-read (#1), then real block succeeds.
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    apiFetchMock.mockResolvedValueOnce(new Response('<html>502 Bad Gateway</html>', { status: 502 }));
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    expect(await screen.findByText('没有收到回应，不知道有没有生效。')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    await waitFor(() => expect(screen.getByText('你的伙伴给它写信，它的回信也不提醒。')).toBeTruthy());
    expect(screen.getByText('它的信，在垃圾箱里')).toBeTruthy();

    // 200 broken body on unblock -> NO ANSWER copy + re-read (#1).
    apiFetchMock.mockResolvedValueOnce(new Response('not-json', { status: 200 }));
    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    expect(await screen.findByText('没有收到回应，不知道有没有生效。')).toBeTruthy();

    // 3. #2: Unblock blocked friend while holding the post-unblock GET /api/mail/friends read:
    // MUST stay on BlockedCardView showing 「正在取消…」 (disabled) and NEVER flash 「已拉黑里没有这位。」!
    const heldListRead = friendsServer.pauseNext('list');
    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    await heldListRead.entered;
    expect(screen.queryByText('已拉黑里没有这位。')).toBeNull();
    const restoringBtn = screen.getByRole('button', { name: '正在取消…' }) as HTMLButtonElement;
    expect(restoringBtn.disabled).toBe(true);

    await act(async () => {
      heldListRead.release();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByRole('button', { name: '不再是好友' })).toBeTruthy());
    expect(screen.getByRole('button', { name: '拉黑' })).toBeTruthy();
  });

  it('walks 3 kept letters via older (c), redirects to list when older is gone, omits title on subjectless letters (a), handles 502 HTML & broken 200 (#1) + re-check (#4), and updates newest on handover (#12)', async () => {
    const friendsServer = createFakeFriendsServer({
      initial: {
        blocked: [
          {
            id: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: '\u3164', // Visually empty name (#5): must fall back to ops@cedar!
            at: '2026-12-20T10:00:00Z',
            was: 'friend',
            quiet: 3,
          },
        ],
        quietLetters: [
          {
            id: 'ql_3',
            senderId: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: '\u3164',
            to: { bot: 'release', name: '发布负责人' },
            at: '2026-12-24T14:50:00Z',
            verified: true,
            first: false,
            subject: '', // Subjectless is normal (a): no <h3> rendered!
            text: 'Newest letter body (no subject).',
            gone_at: '2027-01-23T14:50:00Z',
            gone_on: '2027-01-23',
          },
          {
            id: 'ql_2',
            senderId: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: '\u3164',
            to: { bot: 'main', name: '奶酪包' },
            at: '2026-12-24T14:30:00Z',
            verified: true,
            first: false,
            subject: 'Middle subject',
            text: 'Middle letter body.',
            gone_at: '2027-01-23T14:30:00Z',
            gone_on: '2027-01-23',
          },
          {
            id: 'ql_1',
            senderId: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: '\u3164',
            to: { bot: 'main', name: '奶酪包' },
            at: '2026-12-24T14:10:00Z',
            verified: true,
            first: true,
            subject: 'Oldest subject',
            text: 'Oldest letter body.',
            gone_at: '2027-01-23T14:10:00Z',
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

    renderContacts({ initialEntry: '/contacts?view=quiet', letters: true, isDesktop: false });
    await waitFor(() => expect(document.querySelector('[data-quiet-open-sender="fr_cedar"]')).toBeTruthy());
    // Visually empty U+3164 name falls back cleanly to verified address `ops@cedar` (#5).
    expect(document.querySelector('[data-quiet-open-sender="fr_cedar"]')?.textContent).toContain('ops@cedar');

    // Open newest letter (ql_3): subjectless -> NO <h3>, no 「（没有标题）」!
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_cedar"]')!);
    expect(await screen.findByText('Newest letter body (no subject).')).toBeTruthy();
    expect(document.querySelector('[data-quiet-letter-frame] h3')).toBeNull();
    expect(screen.queryByText('（没有标题）')).toBeNull();
    expect(screen.getByRole('button', { name: '同一个地址还有 2 封。' })).toBeTruthy();

    // Tap 「同一个地址还有 2 封。」 -> opens ql_2 (middle, 1 older remaining).
    fireEvent.click(screen.getByRole('button', { name: '同一个地址还有 2 封。' }));
    expect(await screen.findByText('Middle letter body.')).toBeTruthy();
    expect(screen.getByRole('button', { name: '同一个地址还有 1 封。' })).toBeTruthy();

    // Tap 「同一个地址还有 1 封。」 -> opens ql_1 (oldest, NO `more` line!).
    fireEvent.click(screen.getByRole('button', { name: '同一个地址还有 1 封。' }));
    expect(await screen.findByText('Oldest letter body.')).toBeTruthy();
    expect(screen.queryByText(/同一个地址还有/)).toBeNull();

    // #1 + #4: 502 HTML on hand_over -> triggers letter re-read; letter is STILL there -> 「还没有交给奶酪包。」!
    apiFetchMock.mockResolvedValueOnce(new Response('<html>502 Bad Gateway</html>', { status: 502 }));
    fireEvent.click(screen.getByRole('button', { name: '交给奶酪包' }));
    expect(await screen.findByText('还没有交给奶酪包。')).toBeTruthy();
    expect((screen.getByRole('button', { name: '交给奶酪包' }) as HTMLButtonElement).disabled).toBe(false);

    // #1 + #4: 200 with broken body on hand_over when letter was actually removed on server ->
    // re-read sees 409 changed -> button dead, 「这封信已经不在垃圾箱里了。」, and NO auto-delete line!
    friendsServer.setState({
      quietLetters: friendsServer.getState().quietLetters!.filter((l) => l.id !== 'ql_1'),
    });
    apiFetchMock.mockResolvedValueOnce(new Response('not-json', { status: 200 }));
    fireEvent.click(screen.getByRole('button', { name: '交给奶酪包' }));
    expect(await screen.findByText('这封信已经不在垃圾箱里了。')).toBeTruthy();
    expect((screen.getByRole('button', { name: '交给奶酪包' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByText(/什么都不做/)).toBeNull();

    // Back arrow from oldest letter leads directly to the list!
    fireEvent.click(screen.getByRole('button', { name: '垃圾箱' }));
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts?view=quiet'));

    // Reopen newest (ql_3, older = ql_2), remove ql_2 on another device before tapping 「同一个地址还有 1 封。」 -> returns straight to list with NO error page!
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_cedar"]')!);
    expect(await screen.findByRole('button', { name: '同一个地址还有 1 封。' })).toBeTruthy();
    friendsServer.setState({
      quietLetters: friendsServer.getState().quietLetters!.filter((l) => l.id !== 'ql_2'),
    });
    fireEvent.click(screen.getByRole('button', { name: '同一个地址还有 1 封。' }));
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts?view=quiet'));
    expect(screen.queryByText('这封信已经不在了。')).toBeNull();
  });

  it('preserves 加载更多 count + focus on phone system Back (#7), marks stale list on failed refresh (#11), shows unavailable reason (#10), and updates sender newest on handover (#12)', async () => {
    const manyLetters: FakeQuietLetter[] = [
      {
        id: 'ql_top_2',
        senderId: 'fr_blk_1',
        avibe: 'host1',
        address: 'sender1@host1',
        name: 'Sender 1',
        to: { bot: 'main', name: '奶酪包' },
        at: '2026-12-24T15:00:00Z',
        verified: true,
        first: false,
        subject: 'Second from Sender 1',
        text: 'Body 2',
        gone_at: '2027-01-23T15:00:00Z',
        gone_on: '2027-01-23',
      },
      ...Array.from({ length: 22 }, (_, i) => ({
        id: `ql_${i + 1}`,
        senderId: `fr_blk_${i + 1}`,
        avibe: `host${i + 1}`,
        address: `sender${i + 1}@host${i + 1}`,
        name: `Sender ${i + 1}`,
        to: { bot: 'main', name: '奶酪包' },
        at: `2026-12-24T14:${String(59 - i).padStart(2, '0')}:00Z`,
        verified: true,
        first: i === 0,
        subject: `Subject ${i + 1}`,
        text: `Plain body with https://evil.example and <img src="x">`,
        gone_at: '2027-01-23T14:00:00Z',
        gone_on: '2027-01-23',
      })),
    ];
    const friendsServer = createFakeFriendsServer({
      initial: {
        blocked: Array.from({ length: 22 }, (_, i) => ({
          id: `fr_blk_${i + 1}`,
          avibe: `host${i + 1}`,
          address: `sender${i + 1}@host${i + 1}`,
          name: `Sender ${i + 1}`,
          at: '2026-12-20T10:00:00Z',
          was: 'friend' as const,
          quiet: i === 0 ? 2 : 1,
        })),
        quietLetters: manyLetters,
      },
    });
    const mailboxServer = createFakePartnerMailboxServer({
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'main', open: true, names: [{ name: 'main', note: '', writes_from: true, since: '2026-12-01T00:00:00Z', closed_at: null, back_until: null, returns: true }] }],
    });
    wireServers(friendsServer, mailboxServer);

    renderContacts({ letters: true, isDesktop: false });
    const quietDoor = await screen.findByRole('button', { name: /垃圾箱/ });
    fireEvent.click(quietDoor);
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="fr_blk_1"]')).toBeTruthy());

    // Expand 加载更多 so row 22 is shown.
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_22"]')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_22"]')).toBeTruthy();

    // Open row 22's letter, then trigger phone SYSTEM Back (navigate(-1)):
    // Row 22 MUST STILL BE SHOWN (expanded limit preserved) and focus MUST return to row 22 (#7)!
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_blk_22"]')!);
    await screen.findByText('Subject 22');
    fireEvent.click(screen.getByTestId('sys-back'));
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="fr_blk_22"]')).toBeTruthy());
    await waitFor(() =>
      expect(document.activeElement).toBe(document.querySelector('[data-quiet-open-sender="fr_blk_22"]')),
    );

    // Phone system Back when the opened sender row is GONE focuses the quiet-box title (#7).
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_blk_22"]')!);
    await screen.findByText('Subject 22');
    fireEvent.click(screen.getByRole('button', { name: '交给奶酪包' }));
    expect(await screen.findByText('已交给奶酪包，会像平时一样提醒它。')).toBeTruthy();
    fireEvent.click(screen.getByTestId('sys-back'));
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="fr_blk_22"]')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(document.querySelector('[data-quiet-title]')));

    // #12: Hand over Sender 1's newest (`ql_top_2`) while holding the follow-up `GET /api/mail/quiet`:
    // returning to the list and tapping Sender 1 MUST open `ql_1` (NOT already-handed-over `ql_top_2`)!
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_blk_1"]')!);
    await screen.findByText('Second from Sender 1');
    const heldQuietRefresh = friendsServer.pauseNext('quiet');
    fireEvent.click(screen.getByRole('button', { name: '交给奶酪包' }));
    expect(await screen.findByText('已交给奶酪包，会像平时一样提醒它。')).toBeTruthy();
    fireEvent.click(screen.getByTestId('sys-back'));
    await waitFor(() => expect(document.querySelector('[data-quiet-open-sender="fr_blk_1"]')).toBeTruthy());
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_blk_1"]')!);
    expect(await screen.findByText('Subject 1')).toBeTruthy();
    heldQuietRefresh.release();
    fireEvent.click(screen.getByTestId('sys-back'));
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="fr_blk_1"]')).toBeTruthy());

    // #11: Failed refresh on already-loaded list keeps rows AND says the list is old, and clicking 重试 clears it!
    vi.useFakeTimers();
    friendsServer.queueRefusal('quiet', { error: 'later' });
    await act(async () => {
      for (const h of capturedEventHandlers) h.onFriendsUpdated?.();
      vi.advanceTimersByTime(5_000);
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('暂时读不到列表，先显示上次读到的内容。')).toBeTruthy();
    expect(document.querySelector('[data-quiet-sender-id="fr_blk_1"]')).toBeTruthy();

    // Clicking 再试一次 re-reads and clears the stale notice cleanly.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '再试一次' }));
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByText('暂时读不到列表，先显示上次读到的内容。')).toBeNull();

    // #10: When letters are unavailable (`not_paired`), QuietBoxView shows the pairing reason (NOT 「这里没有信。」).
    vi.useRealTimers();
    cleanup();
    const unpairedServer = createFakeFriendsServer({ initial: { available: false, reason: 'not_paired' } });
    const unpairedMailbox = createFakePartnerMailboxServer({ available: false, reason: 'not_paired' });
    wireServers(unpairedServer, unpairedMailbox);
    renderContacts({ initialEntry: '/contacts?view=quiet', letters: true });
    expect(await screen.findByText('这台 Avibe 还没有和 avibe.bot 配对，所以没有名字，别人找不到它。')).toBeTruthy();
    expect(screen.queryByText('这里没有信。')).toBeNull();
  });

  it('clears restoring mark when another device re-blocks during unblock refresh (R2 #2), keeps phone scroll when blocking a friend far down and going Back (R2 #3), and enforces plain-text/late-letter/first-error/no_partner guards (R2 #4)', async () => {
    // R2 #2: unblock a blocked friend, hold the follow-up GET /api/mail/friends read,
    // re-block that same friend on the server, release -> 「取消拉黑」 MUST be live (not stuck on 正在取消…)!
    const reblockServer = createFakeFriendsServer({
      initial: {
        blocked: [
          {
            id: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar 运维',
            at: '2026-12-20T10:00:00Z',
            was: 'friend',
            quiet: 1,
          },
        ],
      },
    });
    const mailboxServer = createFakePartnerMailboxServer({
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'release', open: true, names: [{ name: 'release', note: '', writes_from: true, since: '2026-12-01T00:00:00Z', closed_at: null, back_until: null, returns: true }] }],
    });
    wireServers(reblockServer, mailboxServer);

    renderContacts({ initialEntry: '/contacts?blocked=fr_cedar', letters: true, isDesktop: true });
    await waitFor(() => expect(screen.getByRole('button', { name: '取消拉黑' })).toBeTruthy());

    // Hold the post-unblock GET /api/mail/friends BEFORE the server computes its response so
    // another device re-blocking on the fake server is reflected when the read is released.
    let resolveHeldList: (() => void) | null = null;
    let enteredHeldList: (() => void) | null = null;
    const heldListEntered = new Promise<void>((resolve) => {
      enteredHeldList = resolve;
    });
    const baseImpl = apiFetchMock.getMockImplementation()!;
    let interceptedOnce = false;
    apiFetchMock.mockImplementation(async (path, init) => {
      const method = (init?.method ?? 'GET').toUpperCase();
      if (!interceptedOnce && method === 'GET' && path === '/api/mail/friends') {
        interceptedOnce = true;
        enteredHeldList?.();
        await new Promise<void>((resolve) => {
          resolveHeldList = resolve;
        });
      }
      return baseImpl(path, init);
    });

    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    await heldListEntered;
    expect((screen.getByRole('button', { name: '正在取消…' }) as HTMLButtonElement).disabled).toBe(true);

    // Another device blocks the friend again before the refresh response is computed.
    await reblockServer.client.blockFriend('fr_cedar');
    await act(async () => {
      resolveHeldList?.();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => {
      const btn = screen.getByRole('button', { name: '取消拉黑' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
    });

    // Codex P2: if unblock succeeds and the follow-up GET /api/mail/friends fails,
    // surface a retryable refresh error on the restoring card so the user can recover without reloading.
    reblockServer.queueRefusal('list', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    expect(await screen.findByText('暂时读不到列表，先显示上次读到的内容。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '再试一次' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '不再是好友' })).toBeTruthy());

    // R2 #3: Phone list scrolled far down -> open friend -> block -> Back:
    // list stays at its scroll position and title takes focus with preventScroll: true!
    cleanup();
    const scrollServer = createFakeFriendsServer({
      initial: {
        friends: [
          {
            id: 'fr_far',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar 运维',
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
        ],
      },
    });
    wireServers(scrollServer, mailboxServer);
    mockIsDesktop = false;
    const { container } = render(
      <div id={APP_SHELL_SCROLL_ID} style={{ overflowY: 'auto' }}>
        <MemoryRouter initialEntries={['/contacts']}>
          <RouteSurfaceActiveContext.Provider value={true}>
            <ApiContext.Provider
              value={
                {
                  getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 0, problem: 0 } }),
                  getBotCard: vi.fn(),
                  connectWorkbenchEvents: vi.fn(() => () => {}),
                } as unknown as ApiContextType
              }
            >
              <InstanceAuthorizationContext.Provider
                value={{
                  remote: false,
                  instanceKind: 'personal',
                  instanceRole: 'owner',
                  capabilities: OWNER_INSTANCE_CAPABILITIES,
                  letters: true,
                }}
              >
                <BotsContext.Provider
                  value={{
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
                  }}
                >
                  <Routes>
                    <Route path="/contacts" element={<ContactsPage />} />
                    <Route path="/contacts/:handle" element={<ContactsPage />} />
                  </Routes>
                  <LocationSpy />
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </div>,
    );
    await waitFor(() => expect(screen.getByText('Cedar 运维')).toBeTruthy());
    const scrollEl = container.querySelector<HTMLElement>(`#${APP_SHELL_SCROLL_ID}`)!;
    scrollEl.scrollTop = 640;
    const titleEl = container.querySelector<HTMLElement>('[data-contacts-title]')!;
    const focusSpy = vi.spyOn(titleEl, 'focus');

    fireEvent.click(screen.getByRole('button', { name: /Cedar 运维/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: '拉黑' })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '取消拉黑' })).toBeTruthy());
    // Go Back to list: friend row is gone (moved to blocked), title gets preventScroll focus and scroll stays 640!
    fireEvent.click(screen.getByTestId('sys-back'));
    await waitFor(() => expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true }));
    expect(scrollEl.scrollTop).toBe(640);

    // R2 #4 (i) + (ii) + (iii) + (iv):
    // (iii) Failed FIRST read of /api/mail/quiet never says 「这里没有信。」.
    cleanup();
    const guardServer = createFakeFriendsServer({
      initial: {
        blocked: [
          {
            id: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar 运维',
            at: '2026-12-20T10:00:00Z',
            was: 'friend',
            quiet: 1,
          },
        ],
        quietLetters: [
          {
            id: 'ql_plain',
            senderId: 'fr_cedar',
            avibe: 'cedar',
            address: 'ops@cedar',
            name: 'Cedar 运维',
            to: { bot: 'release', name: '发布负责人' },
            at: '2026-12-24T14:50:00Z',
            verified: true,
            first: true,
            subject: 'Check https://evil.example',
            text: 'Plain text https://evil.example <img src="https://evil.example/x.png" /> [link](https://evil.example)',
            gone_at: '2027-01-23T14:50:00Z',
            gone_on: '2027-01-23',
          },
        ],
      },
    });
    wireServers(guardServer, mailboxServer);
    guardServer.queueRefusal('quiet', { error: 'later' });
    renderContacts({ initialEntry: '/contacts?view=quiet', letters: true, isDesktop: false });
    expect(await screen.findByText('暂时读不到垃圾箱，稍后再试。')).toBeTruthy();
    expect(screen.queryByText('这里没有信。')).toBeNull();

    // Retry succeeds -> list loads.
    fireEvent.click(screen.getByRole('button', { name: '再试一次' }));
    await waitFor(() => expect(document.querySelector('[data-quiet-open-sender="fr_cedar"]')).toBeTruthy());

    // (ii) Late letter response dropped after user leaves the letter!
    const heldLetter = guardServer.pauseNext('letter');
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_cedar"]')!);
    await heldLetter.entered;
    fireEvent.click(screen.getByRole('button', { name: '垃圾箱' }));
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts?view=quiet'));
    await act(async () => {
      heldLetter.release();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(document.querySelector('[data-quiet-letter-frame]')).toBeNull();
    expect(document.querySelector('[data-quiet-open-sender="fr_cedar"]')).toBeTruthy();

    // (i) Plain-text frame: zero <a> and zero <img> inside kept letter!
    fireEvent.click(document.querySelector('[data-quiet-open-sender="fr_cedar"]')!);
    const frame = await waitFor(() => {
      const el = document.querySelector('[data-quiet-letter-frame]');
      expect(el).toBeTruthy();
      return el!;
    });
    expect(frame.querySelectorAll('a')).toHaveLength(0);
    expect(frame.querySelectorAll('img')).toHaveLength(0);
    expect(frame.textContent).toContain('https://evil.example');

    // (iv) no_partner disables the hand-over button and says why!
    guardServer.queueRefusal('hand_over', { error: 'no_partner' });
    fireEvent.click(screen.getByRole('button', { name: '交给发布负责人' }));
    expect(await screen.findByText('发布负责人已经不是伙伴了，不能交给它。')).toBeTruthy();
    expect((screen.getByRole('button', { name: '交给发布负责人' }) as HTMLButtonElement).disabled).toBe(true);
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
    expect(screen.queryByRole('button', { name: '开通邮箱' })).toBeNull();
    expect(screen.queryByRole('button', { name: '关掉邮箱' })).toBeNull();
    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.queryByText('垃圾箱')).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /复制 release@studio/ }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith('release@studio'));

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

  const MAILBOX = {
    available: true,
    avibe: 'studio',
    bots: [{ bot: 'main', open: true, names: [{ name: 'main', note: '', writes_from: true, since: '2026-12-01T00:00:00Z', closed_at: null, back_until: null, returns: true }] }],
  };
  const stranger = (id: string, over: Partial<FakeQuietLetter> = {}): FakeQuietLetter => ({
    id, senderId: 'st_wang', avibe: 'harbor', address: 'wang@harbor', name: null, to: { bot: 'release', name: 'release' },
    at: `2026-12-24T14:0${id.slice(-1)}:00Z`, reason: 'avibe', subject: '', text: `body of ${id}`, gone_on: '2027-01-23', ...over,
  });

  it('lists strangers apart, offers 加为好友 with the address filled in, and 拉黑 moves the sender to 垃圾箱', async () => {
    const friendsServer = createFakeFriendsServer({
      initial: {
        strangerLetters: [stranger('st_1'), stranger('st_2'), stranger('st_3', {
          senderId: 'st_li', avibe: 'acme', address: 'li@acme', reason: 'new_key' })],
        quietLetters: [stranger('ql_1', { senderId: 'ql_1', reason: 'no_name', to: { bot: '', name: 'hr@studio' } })],
      },
    });
    wireServers(friendsServer, createFakePartnerMailboxServer(MAILBOX));
    renderContacts({ isDesktop: false });
    fireEvent.click(await screen.findByRole('button', { name: /陌生人的来信\s*3/ }));
    expect(await screen.findByText('来的时候不叫醒伙伴，它有空会看。')).toBeTruthy();
    expect(screen.getByText('另一台 Avibe 上的，还不是好友')).toBeTruthy();
    expect(screen.getByText('伙伴给它写过信，但它的钥匙换了').className).toContain('text-gold-ink');
    expect(screen.queryByRole('button', { name: '取消拉黑' })).toBeNull();

    fireEvent.click(screen.getAllByRole('button', { name: '加为好友' })[1]!);
    expect(await screen.findByDisplayValue('wang@harbor')).toBeTruthy();
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    fireEvent.click(document.querySelector('[data-quiet-open-sender="st_wang"]')!);
    expect(await screen.findByText('body of st_2')).toBeTruthy();
    expect(screen.getByText('还不是好友，没有叫醒发布负责人。确实是 harbor 这台 Avibe 发出的；是谁写的，没有人担保。')).toBeTruthy();
    expect(screen.getByText(/^什么都不做：/)).toBeTruthy();
    expect(screen.getByTestId('location-spy').dataset.path).toBe('/contacts?stranger=st_2&sender=st_wang');
    expect(screen.queryByText(/交给/)).toBeNull();

    friendsServer.queueRefusal('block', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.getByText('body of st_2')).toBeTruthy();
    // Two taps before the page draws again: one block, one step back.
    act(() => {
      screen.getByRole('button', { name: '拉黑' }).click();
      screen.getByRole('button', { name: '拉黑' }).click();
    });
    await waitFor(() => expect(screen.queryByText('body of st_2')).toBeNull());
    expect(screen.getByTestId('location-spy').dataset.path).toBe('/contacts?view=strangers');
    expect(await screen.findByText('li@acme')).toBeTruthy();
    await waitFor(() => expect(document.querySelector('[data-quiet-sender-id="st_wang"]')).toBeNull());

    cleanup();
    renderContacts({ isDesktop: false, initialEntry: '/contacts?blocked=blocked-wang@harbor' });
    expect(await screen.findByRole('button', { name: /它的信，在垃圾箱里\s*2/ })).toBeTruthy();

    cleanup();
    renderContacts({ isDesktop: false, initialEntry: '/contacts?view=quiet' });
    expect(await screen.findByText('没有 hr 这个地址，可能写错了')).toBeTruthy();
    expect(screen.getByText(/写给 hr@studio · 1 封/)).toBeTruthy();
    expect(screen.getAllByRole('button', { name: '取消拉黑' })).toHaveLength(1);
    fireEvent.click(document.querySelector('[data-quiet-open-sender="ql_1"]')!);
    expect(await screen.findByText('没有 hr 这个地址，所以没有告诉任何伙伴，可能写错了。')).toBeTruthy();
    expect(screen.queryByText(/交给/)).toBeNull();
  });

  it('has no door for strangers where this Avibe takes none', async () => {
    wireServers(createFakeFriendsServer(), createFakePartnerMailboxServer(MAILBOX));
    renderContacts({ isDesktop: false });
    expect(await screen.findByRole('button', { name: /垃圾箱/ })).toBeTruthy();
    expect(screen.queryByText('陌生人的来信')).toBeNull();
  });

  it('says what an agreement changes: what comes in, or, where strangers may write too, what wakes a partner', async () => {
    const at = '2026-12-24T12:00:00Z';
    const requests = [{ id: 'rq_1', avibe: 'nimbus', address: 'books@nimbus', name: null, wants: { bot: 'release', name: '' }, note: '',
      at, same_owner_claim: false, warning: null, key_changed_on: null }] as never;
    const sent = [{ id: 'se_1', avibe: 'cedar', address: 'ops@cedar', name: null, note: '', by: { kind: 'owner', bot: null }, at, state: 'waiting' }] as never;
    const says = async (strangers: boolean, entry: string, line: string) => {
      wireServers(createFakeFriendsServer({ initial: { requests, sent, ...(strangers ? { strangerLetters: [] } : {}) } }), createFakePartnerMailboxServer(MAILBOX));
      const view = renderContacts({ isDesktop: false, initialEntry: entry });
      expect(await screen.findByText(line)).toBeTruthy();
      view.unmount();
    };
    await says(false, '/contacts?view=requests', '1 位想给你的伙伴写信。你同意了，信才进得来。');
    await says(true, '/contacts?view=requests', '1 位想加你为好友。同意后，来信会叫醒伙伴。');
    await says(false, '/contacts?sent=se_1', '对方同意以后，两边才能写信。');
    await says(true, '/contacts?sent=se_1', '对方同意后，两边的来信都会叫醒伙伴。');
    // Nothing is claimed while the page does not know yet, or cannot.
    for (const [entry, there] of [['/contacts?view=requests', 'books@nimbus'], ['/contacts?sent=se_1', 'ops@cedar']]) {
      wireServers(createFakeFriendsServer({ initial: { requests, sent, strangerLetters: [] } }), createFakePartnerMailboxServer(MAILBOX));
      const real = apiFetchMock.getMockImplementation()!;
      apiFetchMock.mockImplementation((path, init) =>
        String(path).startsWith('/api/mail/strangers') ? Promise.resolve(new Response('{"error":"later"}', { status: 503 })) : real(path, init));
      const view = renderContacts({ isDesktop: false, initialEntry: entry });
      expect((await screen.findAllByText(new RegExp(there))).length).toBeGreaterThan(0);
      expect(screen.queryByText(/才进得来|才能写信|叫醒伙伴/)).toBeNull();
      view.unmount();
    }
  });
});
