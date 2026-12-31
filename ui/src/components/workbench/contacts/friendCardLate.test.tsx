/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { parseLetterFriend, type FriendDealing } from '@/components/workbench/letters/friendsApi';
import i18n from '@/i18n';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));
vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => true }));

import { ContactsPage } from './ContactsPage';
import { FriendCardView } from './FriendCardView';

const NOW = Date.parse('2026-12-31T14:30:00Z');

function makeFriend(dealings: FriendDealing[]) {
  return parseLetterFriend({
    id: 'fr_harbor',
    avibe: 'harbor',
    address: 'qa@harbor',
    name: 'Harbor QA',
    named: true,
    since: '2026-12-20T09:00:00Z',
    added_by: { kind: 'owner', bot: null },
    state: 'friend',
    key_changed: null,
    with: dealings,
    last: dealings[0]?.last ?? null,
  })!;
}

const RELEASE_BOT: Bot = {
  handle: 'release',
  display_name: '发布负责人',
  avatar: { kind: 'emoji', emoji: '🚀', hue: 262 },
  role: '发版验收',
  agent_name: 'release',
  session_id: 'ses_release',
  builtin: false,
  hide_details: true,
  line: '',
  line_set_at: null,
};

function jsonResponse(body: object) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('FriendCardView late-letter line', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });
  afterEach(() => {
    vi.useRealTimers();
    apiFetchMock.mockReset();
    cleanup();
  });

  it('shows nothing when no letters are late', () => {
    render(
      <FriendCardView
        friend={makeFriend([{ bot: 'release', name: '发布负责人', letters: 4, last: '2026-12-31T14:00:00Z' }])}
        now={NOW}
        resolveBotName={() => '发布负责人'}
        onOpenLetters={vi.fn()}
      />,
      { wrapper: MemoryRouter },
    );
    expect(screen.getByText(/4 封信/)).toBeTruthy();
    expect(screen.queryByText(/还没送到/)).toBeNull();
  });

  it('shows quiet singular and plural copy in zh and en, only on the late partner row, and opens letters on click', async () => {
    const onOpenLetters = vi.fn();
    const { rerender } = render(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: '发布负责人', letters: 4, last: '2026-12-31T14:00:00Z', late: 1 },
          { bot: 'pm', name: '产品经理', letters: 2, last: '2026-12-31T13:00:00Z' },
        ])}
        now={NOW}
        resolveBotName={(h) => (h === 'release' ? '发布负责人' : '产品经理')}
        onOpenLetters={onOpenLetters}
      />,
      { wrapper: MemoryRouter },
    );

    const oneZh = screen.getByText('1 封还没送到');
    expect(oneZh.className).toContain('text-muted');
    expect(oneZh.className).not.toMatch(/text-destructive|text-pink|text-gold|border-l/);
    fireEvent.click(oneZh);
    expect(onOpenLetters).toHaveBeenCalledWith('release');

    rerender(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: '发布负责人', letters: 6, last: '2026-12-31T14:00:00Z', late: 3 },
        ])}
        now={NOW}
        resolveBotName={() => '发布负责人'}
        onOpenLetters={onOpenLetters}
      />,
    );
    expect(screen.getByText('3 封还没送到')).toBeTruthy();

    await i18n.changeLanguage('en');
    rerender(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: 'Release lead', letters: 4, last: '2026-12-31T14:00:00Z', late: 1 },
        ])}
        now={NOW}
        resolveBotName={() => 'Release lead'}
        onOpenLetters={onOpenLetters}
      />,
    );
    expect(screen.getByText('1 letter has not arrived yet')).toBeTruthy();

    rerender(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: 'Release lead', letters: 6, last: '2026-12-31T14:00:00Z', late: 3 },
        ])}
        now={NOW}
        resolveBotName={() => 'Release lead'}
        onOpenLetters={onOpenLetters}
      />,
    );
    const threeEn = screen.getByText('3 letters have not arrived yet');
    expect(threeEn).toBeTruthy();
    fireEvent.click(threeEn);
    expect(onOpenLetters).toHaveBeenCalledTimes(2);
    expect(onOpenLetters).toHaveBeenLastCalledWith('release');
  });

  it('refreshes an open contact card as minutes pass so the late line appears and clears without extra navigation', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-31T14:30:00Z'));

    let lateCount = 0;
    apiFetchMock.mockImplementation(async (path) => {
      if (path === '/api/mail/friends') {
        return jsonResponse({
          cannot_check: false,
          friends: [
            {
              id: 'fr_harbor',
              avibe: 'harbor',
              address: 'qa@harbor',
              name: 'Harbor QA',
              named: true,
              since: '2026-12-20T09:00:00Z',
              added_by: { kind: 'owner', bot: null },
              state: 'friend',
              key_changed: null,
              with: [
                {
                  bot: 'release',
                  name: '发布负责人',
                  letters: 4,
                  last: '2026-12-31T14:21:00Z',
                  ...(lateCount > 0 ? { late: lateCount } : {}),
                },
              ],
              last: '2026-12-31T14:21:00Z',
            },
          ],
          proposals: [],
          blocked: [],
        });
      }
      if (path === '/api/mail/friends/count') return jsonResponse({ waiting: 0 });
      if (path === '/api/mail/quiet' || path === '/api/mail/strangers') return jsonResponse({ count: 0, senders: [] });
      if (path === '/api/mail/mailboxes') return jsonResponse({ available: true, avibe: 'studio', bots: [], registering: false });
      return jsonResponse({});
    });

    const api = {
      getHarnessWaitsCounts: vi.fn().mockResolvedValue({ ok: true, counts: { waiting: 0, problem: 0 } }),
      getBotCard: vi.fn(),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;
    const botsState: BotsState = {
      bots: [RELEASE_BOT],
      limit: { count: 1, max: 8 },
      loaded: true,
      listed: true,
      rosterReadOrder: 1,
      mainUnavailable: null,
      refresh: vi.fn(async () => {}),
      botForHandle: (h) => (h === 'release' ? RELEASE_BOT : undefined),
      botForSession: (s) => (s === 'ses_release' ? RELEASE_BOT : undefined),
      displayName: (b) => b.display_name || b.handle,
      holdOrder: () => () => {},
    };

    render(
      <ApiContext.Provider value={api}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'personal',
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            letters: true,
          }}
        >
          <BotsContext.Provider value={botsState}>
            <RouteSurfaceActiveContext.Provider value={true}>
              <MemoryRouter initialEntries={['/contacts?friend=fr_harbor']}>
                <Routes>
                  <Route path="/contacts" element={<ContactsPage />} />
                </Routes>
              </MemoryRouter>
            </RouteSurfaceActiveContext.Provider>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </ApiContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByText(/4 封信/)).toBeTruthy();
    expect(screen.queryByText(/还没送到/)).toBeNull();

    // Letter crosses the 10-minute mark while the card stays open: next minute tick refreshes and shows the line.
    lateCount = 1;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(screen.getByText('1 封还没送到')).toBeTruthy();

    // Letter arrives while the card is open: next minute tick clears the line even if no event arrived.
    lateCount = 0;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(screen.queryByText(/还没送到/)).toBeNull();
  });
});
