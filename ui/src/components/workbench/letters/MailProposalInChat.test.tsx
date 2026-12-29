/* @vitest-environment jsdom */
// A partner's proposal to add somebody to Contacts, shown inside that partner's chat:
// three states (waiting with reason, settled in Contacts with card link, settled not in Contacts),
// answered elsewhere via `mail.friends.updated`, second confirmation question, non-owner / read-only /
// unread list fallback to plain line (never false "not in your Contacts"), and two presses at once.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType, WorkbenchEventHandlers, WorkbenchMessage } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));

import { ToastProvider } from '@/context/ToastProvider';
import { MessageRow } from '../ChatMessageRow';
import { ChatMailFriendsContext } from './chatMailFriendsContext';
import MailProposalInChat from './MailProposalInChat';
import { useFriends } from './useFriends';

const PM_BOT = {
  handle: 'pm',
  display_name: '产品伙伴',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  role: '',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: false,
  line: '',
  line_set_at: null,
} as unknown as Bot;

const LINE = '产品伙伴想加 vibey@rk 进通讯录。';
const PROPOSAL = {
  id: 'prop_1',
  bot: 'pm',
  bot_name: '产品伙伴',
  address: 'vibey@rk',
  reason: '联调需要互相写信',
  at: '2026-12-30T01:00:00Z',
  session: 'ses_pm',
};

const FRIEND = {
  id: 'fr_rk',
  avibe: 'rk',
  address: 'vibey@rk',
  name: 'RK 歪比',
  named: true,
  remark: null,
  since: '2026-12-30T01:05:00Z',
  state: 'friend',
  added_by: { kind: 'them', bot: null },
  key_changed: null,
  same_owner: false,
  with: [],
  last: null,
};

const jsonResp = (body: object, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function LocSpy() {
  const { pathname, search } = useLocation();
  return <span data-testid="loc">{pathname + search}</span>;
}

function mountCard({
  owner = true,
  letters = true,
  readOnly = false,
  onHandlers,
  address = 'vibey@rk',
  proposalId = 'prop_1',
}: {
  owner?: boolean;
  letters?: boolean;
  readOnly?: boolean;
  onHandlers?: (h: WorkbenchEventHandlers) => void;
  address?: string;
  proposalId?: string;
} = {}) {
  const api = {
    connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
      onHandlers?.(h);
      return () => undefined;
    }),
  } as unknown as ApiContextType;
  const bots = {
    bots: [PM_BOT],
    loaded: true,
    listed: true,
    rosterReadOrder: 1,
    limit: { count: 1, max: 10 },
    mainBotUnavailable: null,
    botForHandle: (h?: string | null) => (h === 'pm' ? PM_BOT : undefined),
    botForSession: () => undefined,
    displayName: (b: Bot) => b.display_name,
    holdOrder: () => () => {},
    refresh: vi.fn(async () => undefined),
  } as unknown as BotsState;

  return render(
    <MemoryRouter initialEntries={['/chat/ses_pm']}>
      <RouteSurfaceActiveContext.Provider value>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider
            value={{
              capabilities: owner ? OWNER_INSTANCE_CAPABILITIES : DENIED_INSTANCE_CAPABILITIES,
              letters,
            } as never}
          >
            <BotsContext.Provider value={bots}>
              <Routes>
                <Route
                  path="/chat/:id"
                  element={<MailProposalInChat proposalId={proposalId} address={address} line={LINE} readOnly={readOnly} />}
                />
                <Route path="/contacts" element={<LocSpy />} />
              </Routes>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </MemoryRouter>,
  );
}

describe('MailProposalInChat', () => {
  beforeEach(async () => {
    apiFetchMock.mockReset();
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('shows the proposal card with reason, then turns into a quiet card link once in Contacts, or a quiet line when not in Contacts', async () => {
    let snapshot: object = { cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] };
    apiFetchMock.mockImplementation(async (path) => {
      if (path === '/api/mail/friends') return jsonResp(snapshot);
      return jsonResp({ ok: true });
    });

    const { unmount } = mountCard();
    expect(await screen.findByText(/联调需要互相写信/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '加进来' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '不加' })).toBeTruthy();
    unmount();

    // Settled -> in Contacts (case-insensitive match) with link to card.
    snapshot = { cannot_check: false, friends: [FRIEND], proposals: [], blocked: [], own: [], own_asks: [] };
    mountCard({ address: 'Vibey@RK' });
    const link = await waitFor(() => {
      const el = document.querySelector<HTMLAnchorElement>('[data-mail-proposal-settled="in"]');
      if (!el) throw new Error('missing in-contacts link');
      return el;
    });
    expect(link.textContent).toBe('Vibey@RK 在通讯录里。');
    fireEvent.click(link);
    expect((await screen.findByTestId('loc')).textContent).toBe('/contacts?friend=fr_rk');
    cleanup();

    // Settled -> not in Contacts.
    snapshot = { cannot_check: false, friends: [], proposals: [], blocked: [], own: [], own_asks: [] };
    mountCard({ address: 'vibey@rk' });
    const out = await waitFor(() => {
      const el = document.querySelector('[data-mail-proposal-settled="out"]');
      if (!el) throw new Error('missing not-in-contacts line');
      return el;
    });
    expect(out.textContent).toBe('vibey@rk 不在通讯录里。');
  });

  it('updates live when answered elsewhere via mail.friends.updated', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let handlers: WorkbenchEventHandlers | undefined;
    let answered = false;
    apiFetchMock.mockImplementation(async (path) => {
      if (path === '/api/mail/friends') {
        return jsonResp(
          answered
            ? { cannot_check: false, friends: [FRIEND], proposals: [], blocked: [], own: [], own_asks: [] }
            : { cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] },
        );
      }
      return jsonResp({ ok: true });
    });

    mountCard({ onHandlers: (h) => { handlers = h; } });
    expect(await screen.findByRole('button', { name: '加进来' })).toBeTruthy();

    answered = true;
    act(() => { handlers?.onFriendsUpdated?.(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(5_200); });
    await waitFor(() => expect(document.querySelector('[data-mail-proposal-settled="in"]')?.textContent).toBe('vibey@rk 在通讯录里。'));
  });

  it('handles the second confirmation question when the server asks to confirm a changed key or Avibe', async () => {
    const bodies: unknown[] = [];
    let confirmed = false;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') {
        return jsonResp(
          confirmed
            ? { cannot_check: false, friends: [FRIEND], proposals: [], blocked: [], own: [], own_asks: [] }
            : { cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] },
        );
      }
      if (path === '/api/mail/friends/answer') {
        const parsed = JSON.parse(String(init?.body ?? '{}'));
        bodies.push(parsed);
        if (!parsed.confirmed) {
          return jsonResp({ error: 'confirm', key_changed_on: '2026-12-28' }, 409);
        }
        confirmed = true;
        return jsonResp({ ok: true, friend: FRIEND });
      }
      return jsonResp({ ok: true });
    });

    mountCard();
    fireEvent.click(await screen.findByRole('button', { name: '加进来' }));
    const confirmBtn = await screen.findByRole('button', { name: '仍然加进来' });
    fireEvent.click(confirmBtn);
    await waitFor(() => expect(document.querySelector('[data-mail-proposal-settled="in"]')).not.toBeNull());
    expect(bodies).toEqual([
      { id: 'prop_1', answer: 'agree' },
      { id: 'prop_1', answer: 'agree', confirmed: true },
    ]);
  });

  it('keeps the plain message line with no buttons for non-owners, read-only views, and unreadable lists (never false not-in-Contacts)', async () => {
    // Non-owner: zero /api/mail/friends calls.
    mountCard({ owner: false });
    expect(screen.getByText(LINE)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    expect(document.querySelector('[data-mail-proposal-settled]')).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();
    cleanup();

    // Read-only view: plain line, zero requests.
    mountCard({ readOnly: true });
    expect(screen.getByText(LINE)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();
    cleanup();

    // List fails to load -> plain line, NEVER "不在通讯录里。".
    apiFetchMock.mockResolvedValue(jsonResp({ error: 'later' }, 503));
    mountCard();
    await waitFor(() => expect(apiFetchMock).toHaveBeenCalledTimes(1));
    expect(screen.getByText(LINE)).toBeTruthy();
    expect(document.querySelector('[data-mail-proposal-settled]')).toBeNull();
  });

  it('sends only one request when both buttons or the same button are pressed twice at once', async () => {
    let resolvePost: (() => void) | null = null;
    const postCalls: unknown[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/friends') {
        return jsonResp({ cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] });
      }
      if (path === '/api/mail/friends/answer') {
        postCalls.push(JSON.parse(String(init?.body ?? '{}')));
        await new Promise<void>((resolve) => { resolvePost = resolve; });
        return jsonResp({ ok: true, friend: FRIEND });
      }
      return jsonResp({ ok: true });
    });

    mountCard();
    const addBtn = await screen.findByRole('button', { name: '加进来' });
    const dontBtn = screen.getByRole('button', { name: '不加' });
    fireEvent.click(addBtn);
    fireEvent.click(dontBtn);
    fireEvent.click(addBtn);
    await waitFor(() => expect(postCalls).toHaveLength(1));
    expect(postCalls[0]).toEqual({ id: 'prop_1', answer: 'agree' });
    await act(async () => { resolvePost?.(); });
    expect(postCalls).toHaveLength(1);
  });

  it('renders MailProposalRow from MessageRow for metadata.mail_proposal', async () => {
    apiFetchMock.mockResolvedValue(
      jsonResp({ cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] }),
    );
    const message = {
      id: 'msg_prop_1',
      type: 'result',
      author: 'agent',
      source: 'agent',
      text: LINE,
      metadata: { mail_proposal: 'prop_1', address: 'vibey@rk' },
      content: {},
      created_at: '2026-12-30T01:00:00Z',
    } as unknown as WorkbenchMessage;
    const api = { connectWorkbenchEvents: vi.fn(() => () => undefined) } as unknown as ApiContextType;
    const bots = {
      bots: [PM_BOT],
      loaded: true,
      listed: true,
      rosterReadOrder: 1,
      limit: { count: 1, max: 10 },
      mainBotUnavailable: null,
      botForHandle: (h?: string | null) => (h === 'pm' ? PM_BOT : undefined),
      botForSession: () => undefined,
      displayName: (b: Bot) => b.display_name,
      holdOrder: () => () => {},
      refresh: vi.fn(async () => undefined),
    } as unknown as BotsState;

    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/chat/ses_pm']}>
          <RouteSurfaceActiveContext.Provider value>
            <ApiContext.Provider value={api}>
              <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
                <BotsContext.Provider value={bots}>
                  <MessageRow message={message} agentDisplayName="产品伙伴" messageFontSize={14} />
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </ToastProvider>,
    );
    expect(await screen.findByText(/联调需要互相写信/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '加进来' })).toBeTruthy();
  });

  it('shares a single /api/mail/friends read across many proposal cards on the same chat page', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let handlers: WorkbenchEventHandlers | undefined;
    let getCount = 0;
    let proposals = [PROPOSAL];
    let friends: object[] = [];

    apiFetchMock.mockImplementation(async (path) => {
      if (path === '/api/mail/friends') {
        getCount += 1;
        return jsonResp({ cannot_check: false, friends, proposals, blocked: [], own: [], own_asks: [] });
      }
      return jsonResp({ ok: true });
    });

    function SharedChatProposals() {
      const shared = useFriends();
      return (
        <ChatMailFriendsContext.Provider value={shared}>
          {['prop_1', 'prop_old_1', 'prop_old_2', 'prop_old_3', 'prop_old_4'].map((id) => (
            <MailProposalInChat
              key={id}
              proposalId={id}
              address={id === 'prop_1' ? 'vibey@rk' : `${id}@example`}
              line={LINE}
            />
          ))}
        </ChatMailFriendsContext.Provider>
      );
    }

    const api = {
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;
    const bots = {
      bots: [PM_BOT],
      loaded: true,
      listed: true,
      rosterReadOrder: 1,
      limit: { count: 1, max: 10 },
      mainBotUnavailable: null,
      botForHandle: (h?: string | null) => (h === 'pm' ? PM_BOT : undefined),
      botForSession: () => undefined,
      displayName: (b: Bot) => b.display_name,
      holdOrder: () => () => {},
      refresh: vi.fn(async () => undefined),
    } as unknown as BotsState;

    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/chat/ses_pm']}>
          <RouteSurfaceActiveContext.Provider value>
            <ApiContext.Provider value={api}>
              <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
                <BotsContext.Provider value={bots}>
                  <SharedChatProposals />
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByRole('button', { name: '加进来' })).toBeTruthy();
    expect(document.querySelectorAll('[data-mail-proposal-settled="out"]')).toHaveLength(4);
    expect(getCount).toBe(1);

    // One mail.friends.updated event refreshes the shared snapshot once (not 5 times).
    proposals = [];
    friends = [{ id: 'fr_rk', avibe: 'rk', address: 'vibey@rk', name: 'RK', named: true, remark: null, since: '2026-12-30T01:05:00Z', state: 'friend', added_by: { kind: 'owner', bot: null }, key_changed: null, same_owner: false, last: null, with: [] }];
    act(() => { handlers?.onFriendsUpdated?.(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(5500); });
    await waitFor(() => expect(document.querySelector('[data-mail-proposal-settled="in"]')).not.toBeNull());
    expect(getCount).toBe(2);
  });

  it('never says "not in your Contacts" from a stale shared list when a new proposal card arrives, shares one refresh, and keeps the plain line if refresh fails', async () => {
    let getCount = 0;
    let resolveSecond: ((resp: Response) => void) | null = null;

    apiFetchMock.mockImplementation(async (path) => {
      if (path === '/api/mail/friends') {
        getCount += 1;
        if (getCount === 1) {
          // Initial list loaded BEFORE the proposal existed.
          return jsonResp({ cannot_check: false, friends: [], proposals: [], blocked: [], own: [], own_asks: [] });
        }
        return await new Promise<Response>((resolve) => {
          resolveSecond = resolve;
        });
      }
      return jsonResp({ ok: true });
    });

    function LiveChatHost({ cards }: { cards: { id: string; address: string; line: string }[] }) {
      const shared = useFriends();
      return (
        <ChatMailFriendsContext.Provider value={shared}>
          <span data-testid="loaded">{shared.loaded ? 'yes' : 'no'}</span>
          {cards.map((c) => (
            <MailProposalInChat key={c.id} proposalId={c.id} address={c.address} line={c.line} />
          ))}
        </ChatMailFriendsContext.Provider>
      );
    }

    const api = { connectWorkbenchEvents: vi.fn(() => () => undefined) } as unknown as ApiContextType;
    const bots = {
      bots: [PM_BOT],
      loaded: true,
      listed: true,
      rosterReadOrder: 1,
      limit: { count: 1, max: 10 },
      mainBotUnavailable: null,
      botForHandle: (h?: string | null) => (h === 'pm' ? PM_BOT : undefined),
      botForSession: () => undefined,
      displayName: (b: Bot) => b.display_name,
      holdOrder: () => () => {},
      refresh: vi.fn(async () => undefined),
    } as unknown as BotsState;

    const wrap = (cards: { id: string; address: string; line: string }[]) => (
      <ToastProvider>
        <MemoryRouter initialEntries={['/chat/ses_pm']}>
          <RouteSurfaceActiveContext.Provider value>
            <ApiContext.Provider value={api}>
              <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
                <BotsContext.Provider value={bots}>
                  <LiveChatHost cards={cards} />
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </ToastProvider>
    );

    // 1. Mount chat with no proposal cards yet -> initial GET finishes cleanly (snapshotVersion = 1).
    const view = render(wrap([]));
    await waitFor(() => expect(screen.getByTestId('loaded').textContent).toBe('yes'));
    expect(getCount).toBe(1);

    // 2. Two brand-new proposal cards arrive while the shared snapshot is still at version 1.
    view.rerender(
      wrap([
        { id: 'prop_1', address: 'vibey@rk', line: LINE },
        { id: 'prop_gone', address: 'gone@example', line: '产品伙伴想把 gone@example 加进通讯录。' },
      ]),
    );

    // Neither card may say "不在通讯录里" before the fresh read answers; ONE shared read serves both.
    await waitFor(() => expect(getCount).toBe(2));
    expect(document.querySelector('[data-mail-proposal-settled="out"]')).toBeNull();
    expect(screen.getByText(LINE)).toBeTruthy();
    expect(screen.getByText('产品伙伴想把 gone@example 加进通讯录。')).toBeTruthy();

    // 3. Fresh read arrives with prop_1 (and without prop_gone): prop_1 renders its card, prop_gone settles cleanly.
    await act(async () => {
      resolveSecond?.(
        jsonResp({ cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] }),
      );
    });
    expect(await screen.findByRole('button', { name: '加进来' })).toBeTruthy();
    expect(document.querySelectorAll('[data-mail-proposal-settled="out"]')).toHaveLength(1);
    expect(document.querySelector('[data-mail-proposal-settled="out"]')?.textContent).toContain('gone@example 不在通讯录里。');
    expect(getCount).toBe(2);

    // 4. Another card arrives and its fresh read FAILS: the message's plain line stays (never false "不在通讯录里").
    resolveSecond = null;
    view.rerender(
      wrap([
        { id: 'prop_1', address: 'vibey@rk', line: LINE },
        { id: 'prop_fail', address: 'fail@example', line: '产品伙伴想把 fail@example 加进通讯录。' },
      ]),
    );
    await waitFor(() => expect(getCount).toBe(3));
    await act(async () => {
      resolveSecond?.(jsonResp({ error: 'later' }, 503));
    });
    // Still shows the message's own plain line, never "fail@example 不在通讯录里。".
    expect(screen.getByText('产品伙伴想把 fail@example 加进通讯录。')).toBeTruthy();
    expect(document.body.textContent).not.toContain('fail@example 不在通讯录里。');
  });

  it('does not flash the plain message line after declining a proposal card that mounted on an already-loaded shared list', async () => {
    let getCount = 0;
    let resolvePostRefresh: (() => void) | null = null;

    apiFetchMock.mockImplementation(async (path) => {
      if (path === '/api/mail/friends') {
        getCount += 1;
        if (getCount === 1) {
          return jsonResp({ cannot_check: false, friends: [], proposals: [PROPOSAL], blocked: [], own: [], own_asks: [] });
        }
        // Hold the post-decline refresh open so we observe the immediate state right after 「不加」.
        await new Promise<void>((resolve) => { resolvePostRefresh = resolve; });
        return jsonResp({ cannot_check: false, friends: [], proposals: [], blocked: [], own: [], own_asks: [] });
      }
      if (path === '/api/mail/friends/answer') {
        return jsonResp({ ok: true });
      }
      return jsonResp({ ok: true });
    });

    function SharedDeclineHost({ showCard }: { showCard: boolean }) {
      const shared = useFriends();
      return (
        <ChatMailFriendsContext.Provider value={shared}>
          <span data-testid="loaded">{shared.loaded ? 'yes' : 'no'}</span>
          {showCard ? <MailProposalInChat proposalId="prop_1" address="vibey@rk" line={LINE} /> : null}
        </ChatMailFriendsContext.Provider>
      );
    }

    const api = { connectWorkbenchEvents: vi.fn(() => () => undefined) } as unknown as ApiContextType;
    const bots = {
      bots: [PM_BOT],
      loaded: true,
      listed: true,
      rosterReadOrder: 1,
      limit: { count: 1, max: 10 },
      mainBotUnavailable: null,
      botForHandle: (h?: string | null) => (h === 'pm' ? PM_BOT : undefined),
      botForSession: () => undefined,
      displayName: (b: Bot) => b.display_name,
      holdOrder: () => () => {},
      refresh: vi.fn(async () => undefined),
    } as unknown as BotsState;

    const wrap = (showCard: boolean) => (
      <ToastProvider>
        <MemoryRouter initialEntries={['/chat/ses_pm']}>
          <RouteSurfaceActiveContext.Provider value>
            <ApiContext.Provider value={api}>
              <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
                <BotsContext.Provider value={bots}>
                  <SharedDeclineHost showCard={showCard} />
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </ToastProvider>
    );

    const view = render(wrap(false));
    await waitFor(() => expect(screen.getByTestId('loaded').textContent).toBe('yes'));
    // Card mounts AFTER the shared list was already loaded (mountedAtVersion === 1).
    view.rerender(wrap(true));
    fireEvent.click(await screen.findByRole('button', { name: '不加' }));

    // Immediately settles to "不在通讯录里。" while post-decline refresh is still in flight — never flashes the plain line.
    await waitFor(() => expect(document.querySelector('[data-mail-proposal-settled="out"]')).not.toBeNull());
    expect(screen.queryByText(LINE)).toBeNull();
    await act(async () => { resolvePostRefresh?.(); });
  });
});
