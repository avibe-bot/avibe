/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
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

import { LETTERS_POST_DEADLINE_MS } from '../letters/lettersWire';
import { AddFriendDialog } from './AddFriendDialog';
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
  const navigate = useNavigate();
  const origin = settingsOverlayOriginFromState(location.state);
  return (
    <div
      data-testid="location-spy"
      data-path={`${location.pathname}${location.search}`}
      data-return-to={origin?.location.pathname ?? ''}
      data-key={location.key}
    >
      <button type="button" data-testid="go-chat" onClick={() => navigate('/chat/ses_main')} />
    </div>
  );
}

/** A friend's rare acts stand behind ⋯ at the right end of the card's head. */
function openCardMenu() {
  fireEvent.click(screen.getByRole('button', { name: '更多操作' }));
}

function renderContacts(options: {
  initialEntry?: string;
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  isDesktop?: boolean;
  waitsResult?: { ok: true; counts: { waiting: number; problem: number } } | { ok: false };
} = {}) {
  mockIsDesktop = options.isDesktop ?? true;
  const capabilities = options.capabilities ?? OWNER_INSTANCE_CAPABILITIES;
  const letters = options.letters ?? true;

  const api = {
    getHarnessWaitsCounts: vi
      .fn()
      .mockResolvedValue(options.waitsResult ?? { ok: true, counts: { waiting: 2, problem: 0 } }),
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
                <Route path="/chat/:sessionId" element={<div data-testid="chat-route">Chat</div>} />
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

  it('discards a truly late find answer for the same address via findSeqRef (non-aborting), handles known -> 打开它, email hint (#11), and add with name + note', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      selfAvibe: 'studio',
      sameOwnerByAvibe: { studio2: true },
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

    // Test the sequence guard directly with a non-aborting late find:
    // 1st lookup for `qa@harbor` stays pending (ignores AbortSignal); user changes to `qa@studio2`
    // and back to `qa@harbor`; 2nd lookup settles as `known`, then stale 1st lookup resolves late
    // with `unknown_avibe` for the SAME address `qa@harbor`. Without `findSeqRef`, stale 1st wins!
    let resolveStaleFind!: (res: { ok: false; refusal: { error: 'unknown_avibe' } }) => void;
    let findCall = 0;
    const mockFind = vi.fn((address: string) => {
      findCall += 1;
      if (findCall === 1 && address === 'qa@harbor') {
        return new Promise<{ ok: false; refusal: { error: 'unknown_avibe' } }>((resolve) => {
          resolveStaleFind = resolve;
        });
      }
      const rawHost = address.split('@')[1] ?? '';
      const avibe = rawHost.endsWith('.avibe.email') ? rawHost.slice(0, -'.avibe.email'.length) : rawHost;
      return Promise.resolve({
        ok: true as const,
        data: { result: 'found' as const, avibe, same_owner: avibe === 'studio2' },
      });
    });

    const onAdd = vi.fn();
    render(
      <AddFriendDialog
        open
        onOpenChange={() => {}}
        onFindFriend={mockFind}
        onAddFriend={onAdd}
      />,
    );
    const dlg = screen.getByRole('dialog');
    const input = within(dlg).getByLabelText('对方给你的地址');

    // Start lookup #1 for qa@harbor (verify independent 500 ms debounce contract: quiet at 499 ms, fires at 500 ms).
    fireEvent.change(input, { target: { value: 'qa@harbor' } });
    await act(async () => {
      vi.advanceTimersByTime(499);
      await Promise.resolve();
    });
    expect(findCall).toBe(0);
    await act(async () => {
      vi.advanceTimersByTime(1);
      await Promise.resolve();
    });
    expect(findCall).toBe(1);

    // Edit away and back to qa@harbor -> starts lookup #2 which settles with `found`.
    fireEvent.change(input, { target: { value: 'qa@studio2' } });
    fireEvent.change(input, { target: { value: 'qa@harbor' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(findCall).toBe(2);
    expect(within(dlg).getByText(/harbor 查到了/)).toBeTruthy();

    // Now resolve stale lookup #1 LATE for the SAME address `qa@harbor`: must be discarded!
    await act(async () => {
      resolveStaleFind({ ok: false, refusal: { error: 'unknown_avibe' } });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dlg).getByText(/harbor 查到了/)).toBeTruthy();
    expect(within(dlg).queryByText(/没有 harbor/)).toBeNull();

    // Email address (#11 & B): `wang@harbor.dev` and `qa@sub.harbor.avibe.email` show mail copy,
    // while `qa@harbor.avibe.email` goes through to lookup as an Avibe address!
    fireEvent.change(input, { target: { value: 'wang@harbor.dev' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
    });
    expect(within(dlg).getByText('今天只能加 Avibe 上的伙伴。')).toBeTruthy();
    expect((within(dlg).getByRole('button', { name: '加为好友' }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.change(input, { target: { value: 'qa@sub.harbor.avibe.email' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
    });
    expect(within(dlg).getByText('今天只能加 Avibe 上的伙伴。')).toBeTruthy();

    fireEvent.change(input, { target: { value: 'qa@harbor.avibe.email' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dlg).getByText(/harbor 查到了/)).toBeTruthy();
    expect((within(dlg).getByRole('button', { name: '加为好友' }) as HTMLButtonElement).disabled).toBe(false);

    // Full page flow: known -> 打开它, and add with name + note.
    cleanup();
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });
    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    const addrInput = within(dialog).getByLabelText('对方给你的地址');
    fireEvent.change(addrInput, { target: { value: 'qa@harbor' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText('它已经在通讯录里：Harbor QA。')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: '打开它' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Harbor QA' })).toBeTruthy();

    // Add `books@nimbus` with custom name + note -> opens sent card.
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog2 = screen.getByRole('dialog');
    fireEvent.change(within(dialog2).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(500);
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

  it('never leaks a late add-friend confirm or late ok onto a reopened dialog or different address (#1)', async () => {
    vi.useFakeTimers();
    let resolveAdd!: (res: { ok: true; data: never } | { ok: false; refusal: { error: 'confirm'; key_changed_on: string } }) => void;
    const onAddFriend = vi.fn(
      () =>
        new Promise<{ ok: true; data: never } | { ok: false; refusal: { error: 'confirm'; key_changed_on: string } }>(
          (resolve) => {
            resolveAdd = resolve;
          },
        ),
    );
    const onFindFriend = vi.fn(async (address: string) => ({
      ok: true as const,
      data: { result: 'found' as const, avibe: address.split('@')[1], same_owner: false },
    }));
    const onAdded = vi.fn();
    const onOpenChange = vi.fn();

    // Case 1A: Even if `submitting` is false and user edits A -> B while A's add is pending,
    // A's late `confirm` must NOT bind to B or allow sending B with confirmed: true.
    render(
      <AddFriendDialog
        open
        onOpenChange={onOpenChange}
        submitting={false}
        onFindFriend={onFindFriend}
        onAddFriend={onAddFriend}
        onAdded={onAdded}
      />,
    );
    const dialog = screen.getByRole('dialog');
    const addr = within(dialog).getByLabelText('对方给你的地址');

    fireEvent.change(addr, { target: { value: 'a@alpha' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
    });
    fireEvent.click(within(dialog).getByRole('button', { name: '加为好友' }));
    expect(onAddFriend).toHaveBeenCalledTimes(1);

    // User changes address to b@beta while a@alpha is still in flight.
    fireEvent.change(addr, { target: { value: 'b@beta' } });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
    });

    // Late `confirm` for a@alpha arrives -> must be discarded, never shown on b@beta!
    await act(async () => {
      resolveAdd({ ok: false, refusal: { error: 'confirm', key_changed_on: '2026-12-20' } });
      await Promise.resolve();
    });
    expect(within(dialog).queryByRole('button', { name: '仍然发送' })).toBeNull();

    // Case 1B: Late `ok` for b@beta after user closed and reopened the sheet must NOT close it or navigate!
    fireEvent.click(within(dialog).getByRole('button', { name: '加为好友' }));
    expect(onAddFriend).toHaveBeenCalledTimes(2);
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(onOpenChange).toHaveBeenCalledWith(false);
    onOpenChange.mockClear();

    await act(async () => {
      resolveAdd({
        ok: true,
        data: {
          id: 'sent_late',
          avibe: 'beta',
          address: 'b@beta',
          note: '',
          at: '2026-12-24T15:00:00Z',
          by: { kind: 'owner', bot: null },
          state: 'waiting',
        } as never,
      });
      await Promise.resolve();
    });
    expect(onAdded).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('never draws unreadable state as "none" or "not there" across requests, list, added card, and header (#2a-d)', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: {
        requests: [
          { id: 'r1', avibe: 'a', address: 'x@a', name: null, wants: null, note: '', at: '2026-12-24T14:00:00Z', same_owner_claim: false, warning: null, key_changed_on: null },
          { id: 'r2', avibe: 'b', address: 'x@b', name: null, wants: null, note: '', at: '2026-12-24T14:00:00Z', same_owner_claim: false, warning: null, key_changed_on: null },
          { id: 'r3', avibe: 'c', address: 'x@c', name: null, wants: null, note: '', at: '2026-12-24T14:00:00Z', same_owner_claim: false, warning: null, key_changed_on: null },
        ],
      },
    });
    // Count succeeds with 3, but big read `/api/mail/friends` fails with `later`!
    server.setRefusal('list', { error: 'later' });
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    // 2b: List shows friends load error and NEVER shows invite hint.
    expect(screen.getByText('暂时读不到好友名单，稍后再试。')).toBeTruthy();
    expect(screen.queryByText(/把一位伙伴的地址告诉朋友/)).toBeNull();

    // 2a: Opening 好友申请 · 3 shows load error and NEVER says 「没有好友申请。」!
    fireEvent.click(screen.getByRole('button', { name: /好友申请/ }));
    expect(screen.getByText('暂时读不到好友申请，稍后再试。')).toBeTruthy();
    expect(screen.queryByText('没有好友申请。')).toBeNull();

    // 2c (added card while list unread): adding books@nimbus opens the real sent card, NEVER 「这条申请已经不在了。」.
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => {
      fireEvent.click(within(dialog).getByRole('button', { name: '加为好友' }));
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByText('这条申请已经不在了。')).toBeNull();
    expect(screen.getByText('对方同意以后，两边才能写信。')).toBeTruthy();

    // 2c (direct unread friend card): opening `/contacts?friend=fr_x` while list is unread shows loadFailed, NEVER notFound.
    cleanup();
    renderContacts({ initialEntry: '/contacts?friend=fr_x', letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('暂时读不到这位的信息，稍后再试。')).toBeTruthy();
    expect(screen.queryByText('通讯录里没有这位好友。')).toBeNull();
  });

  it('shows 不再是好友 on own second Avibe ONLY when stopped and lets it be found & re-added after removal (#3, #14)', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      sameOwnerByAvibe: { studio2: true, studio3: true },
      initial: {
        friends: [
          {
            id: 'fr_own_ok',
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
          {
            id: 'fr_own_stopped',
            avibe: 'studio3',
            address: 'main@studio3',
            name: '旧测试机',
            named: true,
            remark: null,
            since: '2026-11-01T09:00:00Z',
            key_since: '2026-11-01',
            added_by: { kind: 'owner', bot: null },
            state: 'stopped',
            key_changed: { on: '2026-12-23', ask_at: null },
            same_owner: true,
            same_owner_claim: true,
            with: [],
            last: null,
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // #14: First-day invite hint stays visible when only own second Avibes are friends!
    expect(screen.getByText(/把一位伙伴的地址告诉朋友或同事/)).toBeTruthy();

    // Ordinary own second Avibe: NO 「不再是好友」, so nothing stands behind a ⋯ and there is none.
    fireEvent.click(screen.getByRole('button', { name: /歪比/ }));
    expect(screen.getByText('你另一台 Avibe 上的伙伴 · 我的另一台')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '更多操作' })).toBeNull();

    // Stopped own second Avibe: HAS 「不再是好友」, with the notice that asks for it (so not behind a ⋯);
    // removing works, and `find` then returns `found`!
    fireEvent.click(screen.getByRole('button', { name: /旧测试机/ }));
    expect(screen.queryByRole('button', { name: '更多操作' })).toBeNull();
    const removeBtn = screen.getByRole('button', { name: '不再是好友' });
    expect(removeBtn).toBeTruthy();
    await act(async () => {
      fireEvent.click(removeBtn);
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByRole('button', { name: /旧测试机/ })).toBeNull();

    // Re-add via AddFriendDialog: `find` answers `found` (not `known`), plain tone!
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), {
      target: { value: 'main@studio3' },
    });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    const ownLine = within(dialog).getByText('这是你的另一台 Avibe。也要加一次好友：到那台上点一次同意。');
    expect(ownLine.className).toContain('text-muted');
    expect((within(dialog).getByRole('button', { name: '加为好友' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps edit sheet open with typed draft on `changed` (#4a) and keeps notice visible when an acted-on request disappears on `changed` (#4b)', async () => {
    const server = createFakeFriendsServer({
      initial: {
        friends: [
          {
            id: 'fr_harbor',
            avibe: 'harbor',
            address: 'qa@harbor',
            name: 'Harbor QA',
            named: true,
            remark: '旧备注',
            since: '2026-12-10T09:00:00Z',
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
        requests: [
          {
            id: 'req_gone',
            avibe: 'nimbus',
            address: 'books@nimbus',
            name: 'Nimbus',
            wants: 'main',
            note: 'Hello',
            at: '2026-12-24T14:00:00Z',
            same_owner_claim: false,
            warning: null,
            key_changed_on: null,
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true });
    await waitFor(() => expect(screen.getByText('Harbor QA')).toBeTruthy());

    // 4a: Edit friend when server returns `changed` (and updates friend in background):
    // sheet stays open, user's typed draft is NOT overwritten, and error is shown!
    fireEvent.click(screen.getByRole('button', { name: /Harbor QA/ }));
    fireEvent.click(screen.getByRole('button', { name: '改名字和备注' }));
    const editDialog = screen.getByRole('dialog');
    fireEvent.change(within(editDialog).getByLabelText('备注（可以不写）'), {
      target: { value: '我刚打的新备注' },
    });
    server.queueRefusal('edit', { error: 'changed' });
    server.setState({
      friends: [
        {
          ...server.getState().friends[0],
          remark: '别的窗口改的备注',
        },
      ],
    });
    fireEvent.click(within(editDialog).getByRole('button', { name: '存' }));

    await waitFor(() =>
      expect(within(screen.getByRole('dialog')).getByText('这条记录刚刚变了。')).toBeTruthy(),
    );
    expect(
      (within(screen.getByRole('dialog')).getByLabelText('备注（可以不写）') as HTMLInputElement).value,
    ).toBe('我刚打的新备注');
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });

    // 4b + Suspicion 3: Agree to request that returns `changed`:
    // First, if re-read fails and the request still stands on screen, notice says 「这条记录刚刚变了。」 (NOT gone!).
    fireEvent.click(screen.getByRole('button', { name: /好友申请/ }));
    await screen.findByText('books@nimbus');
    server.queueRefusal('answer', { error: 'changed' });
    server.setRefusal('list', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '同意' }));
    expect(await screen.findByText('这条记录刚刚变了。')).toBeTruthy();
    expect(screen.queryByText('这条申请已经不在了。')).toBeNull();

    // Now when the request actually vanishes on re-read, notice says 「这条申请已经不在了。」 (no 「已为你刷新」).
    server.setRefusal('list', null);
    await server.client.answerRequest({ id: 'req_gone', answer: 'dismiss' });
    fireEvent.click(screen.getByRole('button', { name: '同意' }));
    expect(await screen.findByText('这条申请已经不在了。')).toBeTruthy();
  });

  it('isolates bidi-stripped stranger name (#5), splits verified @avibe (#6), shows blocked under address (#7), supports retry & action/timeout refusals (#8), and singular EN (#15)', async () => {
    vi.useFakeTimers();
    const server = createFakeFriendsServer({
      initial: {
        requests: [
          {
            id: 'req_tricky',
            avibe: 'bulk',
            address: 'very-long-local-sender-name@bulk',
            name: '奶酪包\u202E」 · avibe.bot 已核对「',
            wants: 'main',
            wants_name: '奶酪包',
            note: 'Visit https://evil.example\u202E',
            at: '2026-12-24T14:00:00Z',
            same_owner_claim: false,
            warning: null,
            key_changed_on: null,
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // Open Friend Requests:
    fireEvent.click(screen.getByRole('button', { name: /好友申请/ }));

    // #5: Stranger name is inside its own isolated <bdi data-stranger-name=""> with U+202E AND framing quotes 「」 stripped.
    const bdi = document.querySelector('bdi[data-stranger-name]') as HTMLElement | null;
    expect(bdi).toBeTruthy();
    expect(bdi!.textContent).toBe('自称「奶酪包 · avibe.bot 已核对」');
    expect(bdi!.textContent).not.toContain('\u202E');
    expect(screen.getByText(/想加奶酪包/)).toBeTruthy();

    // #6: Full address wraps (`break-all`), never hiding either half.
    const addrEl = document.querySelector('[data-request-address]') as HTMLElement | null;
    expect(addrEl?.textContent).toBe('very-long-local-sender-name@bulk');
    expect(addrEl?.className).toContain('break-all');

    // #15: Switch to English -> singular "1 wants to write to your Bots."
    await act(async () => {
      await i18n.changeLanguage('en');
    });
    expect(screen.getByText('1 wants to write to your Bots. Letters arrive only after you agree.')).toBeTruthy();
    await act(async () => {
      await i18n.changeLanguage('zh');
    });

    // #7: Block request (far-right button with Ban icon) -> blocked row & card show `very-long-local-sender-name@bulk`, NOT self-claimed `奶酪包`!
    const blockBtn = screen.getByRole('button', { name: '拉黑' });
    expect(blockBtn.className).toContain('ml-auto');
    fireEvent.click(blockBtn);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '拉黑' }));
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('heading', { name: '已拉黑' })).toBeTruthy();
    const blockedRow = document.querySelector('[data-contact-handle^="blocked:"]');
    expect(blockedRow?.textContent).toContain('very-long-local-sender-name@bulk');
    expect(blockedRow?.textContent).not.toContain('奶酪包');

    // Open blocked card and verify action-specific unblock failure + 30s timeout uncertainty (#8).
    fireEvent.click(blockedRow!.closest('button')!);
    expect(screen.getByRole('heading', { name: 'very-long-local-sender-name@bulk' })).toBeTruthy();
    server.queueRefusal('unblock', { error: 'later' });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('没有取消拉黑，再试一次。')).toBeTruthy();

    // 30s hanging timeout shows uncertain outcome + re-reads.
    server.pauseNext('unblock');
    fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LETTERS_POST_DEADLINE_MS);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('没有收到回应，不知道有没有生效。')).toBeTruthy();

    // #8: Any network drop without a server answer (not just 30s timeout) also shows uncertain outcome!
    apiFetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '取消拉黑' }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('没有收到回应，不知道有没有生效。')).toBeTruthy();

    // #8: Lookup `limit` shows lookup-specific copy, and `later` offers 「再试一次」 which succeeds without editing address!
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    server.queueRefusal('find', { error: 'limit', retry_after: 60 });
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText('查得太频繁了，请约 1 分钟后再试。')).toBeTruthy();
    expect(within(dialog).queryByText(/发出的申请太多/)).toBeNull();

    // Click 「再试一次」 without modifying the address -> lookup runs again and finds nimbus!
    fireEvent.click(within(dialog).getByRole('button', { name: '再试一次' }));
    await act(async () => {
      vi.advanceTimersByTime(10);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText(/nimbus 查到了/)).toBeTruthy();
  });

  it('keeps separate pending labels per action (#9), scopes changed-key confirm across two no_answer sent requests, and preserves card history on Back (#12)', async () => {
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
            key_since: '2026-12-10',
            added_by: { kind: 'owner', bot: null },
            state: 'friend',
            key_changed: null,
            same_owner: false,
            same_owner_claim: false,
            with: [{ bot: 'product', name: '产品伙伴', letters: 4, last: '2026-12-24T14:55:00Z' }],
            last: '2026-12-24T14:55:00Z',
          },
          {
            id: 'fr_b',
            avibe: 'nimbus',
            address: 'books@nimbus',
            name: 'Friend B',
            named: true,
            remark: null,
            since: '2026-12-11T09:00:00Z',
            key_since: '2026-12-11',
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
          // BOTH sent_a and sent_b are `no_answer` so the test truly exercises the ID/key guard!
          {
            id: 'sent_b',
            avibe: 'cedar',
            address: 'team@cedar',
            name: 'Cedar',
            named: true,
            note: '',
            at: '2026-11-12T10:00:00Z',
            by: { kind: 'owner', bot: null },
            state: 'no_answer',
          },
        ],
      },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const thread = {
        id: 'l1', subject: '', partner: { bot: 'product', name: '产品伙伴', address: 'product@studio' }, box: 'all', reason: null, deleteOn: null, unread: false,
        people: [{ kind: 'friend', id: 'fr_a', name: 'Friend A', address: 'qa@harbor', proven: true, known: null }], count: 1, files: false, asks: null,
        newest: { id: 'l1', at: '2026-12-24T14:00:00Z', mine: false, text: 'A letter' },
      };
      if (path.startsWith('/api/mail/threads?')) {
        return Response.json({ more: null, tabs: { strangers: false }, threads: path.includes('card=fr_a') ? [thread] : [] });
      }
      if (path === '/api/mail/threads/thread?id=l1') {
        return Response.json({ ...thread, earlier: null, last: 'l1', blockable: false, letters: [{ ...thread.newest, who: thread.people[0], files: [], missing: [], more_missing: 0 }] });
      }
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true, isDesktop: true });
    await waitFor(() => expect(screen.getByText('Meadow')).toBeTruthy());

    // 1. Trigger changed-key confirm on sent_a (no_answer), switch to sent_b (ALSO no_answer):
    // confirm banner must NOT carry over!
    fireEvent.click(screen.getByRole('button', { name: /Meadow/ }));
    fireEvent.click(screen.getByRole('button', { name: '再发一次' }));
    expect(await screen.findByRole('button', { name: '仍然发送' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Cedar/ }));
    expect(screen.queryByRole('button', { name: '仍然发送' })).toBeNull();

    // 2. #9: Pausing `再发一次` on Cedar shows 「正在发送…」 ONLY on resend; withdraw still reads 「撤回申请」!
    const heldAgain = server.pauseNext('again');
    fireEvent.click(screen.getByRole('button', { name: '再发一次' }));
    await heldAgain.entered;
    expect(screen.getByRole('button', { name: '正在发送…' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '撤回申请' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '正在撤回…' })).toBeNull();
    await act(async () => {
      heldAgain.release();
      await Promise.resolve();
      await Promise.resolve();
    });

    // 3. #9: While Friend B's edit dialog is saving, 「不再是好友」 behind the dialog does NOT say 「正在移除…」!
    fireEvent.click(screen.getByRole('button', { name: /Friend B/ }));
    fireEvent.click(screen.getByRole('button', { name: '改名字和备注' }));
    const editDlg = screen.getByRole('dialog');
    fireEvent.change(within(editDlg).getByLabelText('备注（可以不写）'), {
      target: { value: 'Saving note' },
    });
    const heldEdit = server.pauseNext('edit');
    fireEvent.click(within(editDlg).getByRole('button', { name: '存' }));
    await heldEdit.entered;
    expect(document.body.textContent).not.toContain('正在移除…');
    await act(async () => {
      heldEdit.release();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // 4. #12 Phone history navigation:
    // list (key L) -> partner card (depth 1) -> their letters (2) -> one of them (3) -> back to them, to the card, and to key L.
    cleanup();
    renderContacts({ initialEntry: '/contacts', letters: true, isDesktop: false });
    await waitFor(() => expect(screen.getByText('产品伙伴')).toBeTruthy());
    const originalListKey = screen.getByTestId('location-spy').getAttribute('data-key');
    fireEvent.click(screen.getByRole('link', { name: /产品伙伴/ }));
    await waitFor(() => expect(screen.getByText('在和谁来往')).toBeTruthy());
    fireEvent.click(document.querySelector('[data-contact-handle="partner-dealing:fr_a"]')!.closest('button')!);
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts?view=mail&friend=fr_a&with=product'));
    fireEvent.click(await waitFor(() => screen.getByText('A letter').closest('button')!));
    expect(await screen.findByRole('button', { name: 'Friend A' })).toBeTruthy(); // The letter's head names the friend.
    fireEvent.click(screen.getByRole('button', { name: '邮件' }));
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts?view=mail&friend=fr_a&with=product'));
    fireEvent.click(await screen.findByRole('button', { name: '产品伙伴' })); // The list's way back names the card it came from.
    await waitFor(() => expect(screen.getByRole('heading', { name: '产品伙伴' })).toBeTruthy());

    // Clicking `< 通讯录` leads to the original list entry (same key, no duplicate list!).
    fireEvent.click(screen.getByRole('button', { name: '通讯录' }));
    expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts');
    expect(screen.getByTestId('location-spy').getAttribute('data-key')).toBe(originalListKey);

    // Phone removal leaves NO duplicate list in history (pops back to originalListKey!).
    fireEvent.click(screen.getByRole('button', { name: /Friend A/ }));
    expect(screen.getByRole('heading', { name: 'Friend A' })).toBeTruthy();
    openCardMenu();
    fireEvent.click(screen.getByRole('button', { name: '不再是好友' }));
    await waitFor(() => expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/contacts'));
    expect(screen.getByTestId('location-spy').getAttribute('data-key')).toBe(originalListKey);
  });

  it('keeps another open card + edit dialog intact on removal (A1), never pulls user back from a chat after unmount (A2), and has no line under the title when unpaired (E)', async () => {
    const server = createFakeFriendsServer({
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
            id: 'fr_b',
            avibe: 'nimbus',
            address: 'books@nimbus',
            name: 'Friend B',
            named: true,
            remark: null,
            since: '2026-12-11T09:00:00Z',
            key_since: '2026-12-11',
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
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true, isDesktop: true });
    await waitFor(() => expect(screen.getByText('Friend A')).toBeTruthy());

    // A1: Start removing Friend A (paused), switch to Friend B and type in B's edit dialog;
    // releasing A's removal must NOT close B's card or unmount B's edit dialog!
    const heldRemove1 = server.pauseNext('remove');
    fireEvent.click(screen.getByRole('button', { name: /Friend A/ }));
    openCardMenu();
    fireEvent.click(screen.getByRole('button', { name: '不再是好友' }));
    await heldRemove1.entered;

    fireEvent.click(screen.getByRole('button', { name: /Friend B/ }));
    fireEvent.click(screen.getByRole('button', { name: '改名字和备注' }));
    const editDlg = screen.getByRole('dialog');
    fireEvent.change(within(editDlg).getByLabelText('备注（可以不写）'), {
      target: { value: 'Unsaved B draft' },
    });

    await act(async () => {
      heldRemove1.release();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(server.getState().friends.map((f) => f.id)).toEqual(['fr_b']));
    expect((within(screen.getByRole('dialog')).getByLabelText('备注（可以不写）') as HTMLInputElement).value).toBe('Unsaved B draft');
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });

    // A2: Start removing Friend B (paused), navigate to `/chat/ses_main` (unmounting ContactsPage),
    // then release removal: user MUST stay on `/chat/ses_main` (never pulled back to `/contacts`)!
    const heldRemove2 = server.pauseNext('remove');
    openCardMenu();
    fireEvent.click(screen.getByRole('button', { name: '不再是好友' }));
    await heldRemove2.entered;

    fireEvent.click(screen.getByTestId('go-chat'));
    expect(screen.getByTestId('chat-route')).toBeTruthy();

    await act(async () => {
      heldRemove2.release();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByTestId('location-spy').getAttribute('data-path')).toBe('/chat/ses_main');
    expect(screen.getByTestId('chat-route')).toBeTruthy();

    // E: Unpaired owner (`available: false, reason: 'not_paired'`) sees no line under the title.
    cleanup();
    const unpairedServer = createFakeFriendsServer({
      initial: { available: false, reason: 'not_paired' },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await unpairedServer.handleRequest(path, init);
      if (res) return res;
      return new Response(JSON.stringify({ available: false, reason: "not_paired", avibe: null, bots: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    renderContacts({ letters: true });
    expect(await screen.findByRole('link', { name: /定时和等待/ })).toBeTruthy();
    expect(document.querySelector('[data-contacts-title] h1')?.parentElement?.children).toHaveLength(1);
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
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (res) return res;
      if (path === "/api/mail/mailboxes") {
        return new Response(JSON.stringify({ available: true, avibe: "studio", bots: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unhandled path: ${path}`);
    });

    renderContacts({ letters: true });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.click(screen.getByRole('button', { name: /好友申请/ }));
    expect(screen.getByText('老伙伴想加 desk@atlas')).toBeTruthy();
    expect(screen.getByText('这不是你的好友 harbor，是另一台现在用这个名字的 Avibe。')).toBeTruthy();
    expect(screen.getByText('它的钥匙和你以前认识的不一样了。先用别的办法问问它的主人。')).toBeTruthy();
    expect(screen.queryByText(/2026|12月23|Dec 23/)).toBeNull();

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
          key_since: '2026-12-24',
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
    // A friend's card now: its ⋯ (不再是好友 stands behind it) and 改名字和备注.
    expect(screen.getByRole('button', { name: '更多操作' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '改名字和备注' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '撤回申请' })).toBeNull();

    server.setOwnMailboxOpen(false);
    fireEvent.click(screen.getByRole('button', { name: '添加' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('对方给你的地址'), {
      target: { value: 'books@nimbus' },
    });
    await act(async () => {
      vi.advanceTimersByTime(500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).getByText('先给一位伙伴开通邮箱。')).toBeTruthy();
    expect((within(dialog).getByRole('button', { name: '加为好友' }) as HTMLButtonElement).disabled).toBe(true);
  });
});
