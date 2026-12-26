import { describe, expect, it } from 'vitest';

import i18n from '@/i18n';
import type { LetterFriend, LetterSentRequest } from '@/components/workbench/letters/friendsApi';

import {
  buildBlockedRows,
  buildFriendAndSentRows,
  buildOutsideFriendRow,
  buildPartnerDealings,
  daysUntilExpiry,
  formatFriendsRefusal,
  formatShortLocalDate,
  resolveContactsHeaderStateWithFriends,
  resolvePartnerDisplayName,
  sanitizeDisplayText,
  sanitizeFriendNameInput,
  sanitizeFriendNoteInput,
  sanitizeFriendRemarkInput,
  sanitizeStrangerName,
  sortFriendsForList,
} from './friendsModel';

const NOW = Date.parse('2026-12-24T15:00:00Z');
const t = i18n.getFixedT('zh');

function makeFriend(overrides: Partial<LetterFriend> = {}): LetterFriend {
  return {
    id: 'fr_1',
    avibe: 'harbor',
    address: 'qa@harbor',
    name: null,
    named: false,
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
    ...overrides,
  };
}

describe('friendsModel', () => {
  it('sorts friends by newest last first, then newest since', () => {
    const a = makeFriend({ id: 'a', since: '2026-12-20T00:00:00Z', last: null });
    const b = makeFriend({ id: 'b', since: '2026-12-01T00:00:00Z', last: '2026-12-24T10:00:00Z' });
    const c = makeFriend({ id: 'c', since: '2026-12-05T00:00:00Z', last: '2026-12-24T14:30:00Z' });
    const d = makeFriend({ id: 'd', since: '2026-12-22T00:00:00Z', last: null });
    expect(sortFriendsForList([a, b, c, d]).map((f) => f.id)).toEqual(['c', 'b', 'd', 'a']);
  });

  it('writes 「我的另一台」 ONLY for same_owner === true (never for null or same_owner_claim alone)', () => {
    const own = buildOutsideFriendRow(
      makeFriend({ name: '歪比', same_owner: true, same_owner_claim: true }),
      t,
      NOW,
      () => '',
    );
    expect(own.aside).toBe('我的另一台');

    const unknownOwner = buildOutsideFriendRow(
      makeFriend({ name: '歪比', avibe: 'studio2', same_owner: null, same_owner_claim: true }),
      t,
      NOW,
      () => '',
    );
    expect(unknownOwner.aside).toBe('studio2');
    expect(unknownOwner.aside).not.toBe('我的另一台');
  });

  it('shows latest dealing, just-agreed line (request-out 6), or 还没有来往', () => {
    const withDealings = buildOutsideFriendRow(
      makeFriend({
        name: 'Harbor QA',
        with: [
          { bot: 'old_bot', name: '已移除伙伴', letters: 2, last: '2026-12-24T14:55:00Z' },
          { bot: 'main', name: '奶酪包', letters: 5, last: '2026-12-24T12:00:00Z' },
        ],
      }),
      t,
      NOW,
      () => '',
    );
    expect(withDealings.line).toContain('和已移除伙伴来往');

    const justAgreed = buildOutsideFriendRow(
      makeFriend({ since: '2026-12-24T14:59:30Z', with: [] }),
      t,
      NOW,
      () => '',
    );
    expect(justAgreed.line).toContain('成为好友 · ');

    // D: `now` rounded down to minute (15:00:00) while `since` is 20 s later (15:00:20) still shows 成为好友 · 刚刚!
    const justAgreedSameMinute = buildOutsideFriendRow(
      makeFriend({ since: '2026-12-24T15:00:20Z', with: [] }),
      t,
      NOW,
      () => '',
    );
    expect(justAgreedSameMinute.line).toContain('成为好友 · ');

    const none = buildOutsideFriendRow(makeFriend({ with: [] }), t, NOW, () => '');
    expect(none.line).toBe('还没有来往');

    const stopped = buildOutsideFriendRow(makeFriend({ state: 'stopped' }), t, NOW, () => '');
    expect(stopped.line).toBe('它换了钥匙，信停了');
    expect(stopped.tone).toBe('warning');
  });

  it('turns friends[].with around for partner cards newest first', () => {
    const friends = [
      makeFriend({
        id: 'fr_older',
        name: 'Atlas Support',
        address: 'desk@atlas',
        with: [{ bot: 'product', name: '产品伙伴', letters: 2, last: '2026-12-23T10:00:00Z' }],
      }),
      makeFriend({
        id: 'fr_newer',
        name: 'Harbor QA',
        address: 'qa@harbor',
        with: [{ bot: 'product', name: '产品伙伴', letters: 5, last: '2026-12-24T14:50:00Z' }],
      }),
      makeFriend({
        id: 'fr_other',
        name: 'Nimbus',
        address: 'books@nimbus',
        with: [{ bot: 'main', name: '奶酪包', letters: 1, last: '2026-12-24T14:59:00Z' }],
      }),
    ];
    const dealings = buildPartnerDealings('product', friends, t, NOW);
    expect(dealings.map((d) => d.friendId)).toEqual(['fr_newer', 'fr_older']);
    expect(dealings[0].line).toContain('qa@harbor');
    expect(dealings[0].line).toContain('5 封信');
  });

  it('writes an unnamed friend\'s address once, and calls a partner what the list calls it', () => {
    const own = { bot: 'main', name: 'main', letters: 3, last: '2026-12-24T14:00:00Z' };
    const [unnamed] = buildPartnerDealings('main', [makeFriend({ with: [own] })], t, NOW);
    expect([unnamed.name, unnamed.line]).toEqual(['qa@harbor', '3 封信 · 1 小时前']);
    const [named] = buildPartnerDealings('main', [makeFriend({ name: 'QA', with: [own] })], t, NOW);
    expect(named.line).toBe('qa@harbor · 3 封信 · 1 小时前');

    const names: Record<string, string> = { main: '歪比', ops: 'ops' };
    const roster = (handle: string) => names[handle] ?? '';
    expect(resolvePartnerDisplayName('main', 'main', roster)).toBe('歪比');
    // Renamed to its own handle, while the friends were read before that.
    expect(resolvePartnerDisplayName('ops', '运维', roster)).toBe('ops');
    // A partner that is gone from the list keeps the name the server still knows.
    expect(resolvePartnerDisplayName('old', '旧伙伴', roster)).toBe('旧伙伴');
    expect(resolvePartnerDisplayName('old', null, roster)).toBe('old');
  });

  it('renders sent rows with optional name and blocked rows strictly under verified address (#7)', () => {
    const sent: LetterSentRequest[] = [
      {
        id: 's1',
        avibe: 'atlas',
        address: 'desk@atlas',
        name: 'Atlas 客服',
        named: true,
        note: '',
        at: '2026-12-24T12:00:00Z',
        by: { kind: 'owner', bot: null },
        state: 'waiting',
      },
      {
        id: 's2',
        avibe: 'meadow',
        address: 'hi@meadow',
        name: null,
        named: false,
        note: '',
        at: '2026-11-10T12:00:00Z',
        by: { kind: 'owner', bot: null },
        state: 'no_answer',
      },
    ];
    const rows = buildFriendAndSentRows([], sent, t, NOW, () => '');
    expect(rows[0]).toMatchObject({ title: 'Atlas 客服', mono: false, aside: 'atlas', line: '等对方同意' });
    expect(rows[1]).toMatchObject({ title: 'hi@meadow', mono: true, line: '30 天没有回应' });

    // Even if a blocked stranger gave itself the name 「奶酪包」, the row displays its verified address.
    const blocked = buildBlockedRows(
      [{ id: 'b1', avibe: 'bulk', address: 'deals@bulk', name: '奶酪包', at: '2026-12-20T10:00:00Z' }],
      t,
    );
    expect(blocked[0]).toEqual({ id: 'b1', title: 'deals@bulk', mono: true, line: '已拉黑' });
  });

  it('sanitizes bidi marks and zero-width chars everywhere, strips U+2800/U+1160/U+3164 from names ONLY (not letter text), and caps single-line inputs', () => {
    expect(sanitizeDisplayText('A\u202EB\u200BC\u2066D\uFEFF')).toBe('ABCD');
    expect(sanitizeDisplayText('A\u2800B\u1160C')).toBe('A\u2800B\u1160C');
    expect(sanitizeStrangerName('\u3164\u2800 \u1160\uFFA0').trim()).toBe('');
    expect(sanitizeStrangerName('A」 · 已核对「『“”„"')).toBe('A · 已核对');
    expect(sanitizeFriendNameInput('a\nb\tc\u0007')).toBe('a b c');
    expect(Array.from(sanitizeFriendNameInput('字'.repeat(80)))).toHaveLength(64);
    expect(Array.from(sanitizeFriendNoteInput('字'.repeat(120)))).toHaveLength(100);
    expect(Array.from(sanitizeFriendRemarkInput('字'.repeat(250)))).toHaveLength(200);
  });

  it('requires EVERY readable source before saying 「没有新的事。」 (#2d)', () => {
    expect(
      resolveContactsHeaderStateWithFriends({
        waitsCounts: { waiting: 4, problem: 2 },
        canReadWaits: true,
        lettersEnabled: true,
        waitingRequests: 3,
        t,
      }),
    ).toBe('2 个定时出了问题。3 份好友申请在等你。');

    expect(
      resolveContactsHeaderStateWithFriends({
        waitsCounts: { waiting: 4, problem: 0 },
        canReadWaits: true,
        lettersEnabled: true,
        waitingRequests: 0,
        t,
      }),
    ).toBe('没有新的事。');

    // Waits unread (null) with 0 requests MUST NOT say 「没有新的事。」.
    expect(
      resolveContactsHeaderStateWithFriends({
        waitsCounts: null,
        canReadWaits: true,
        lettersEnabled: true,
        waitingRequests: 0,
        t,
      }),
    ).toBeUndefined();

    // 0 waits while requests are still loading/unreadable (null) MUST NOT say 「没有新的事。」.
    expect(
      resolveContactsHeaderStateWithFriends({
        waitsCounts: { waiting: 4, problem: 0 },
        canReadWaits: true,
        lettersEnabled: true,
        waitingRequests: null,
        t,
      }),
    ).toBeUndefined();
  });

  it('formats action-specific refusals, lookup rate limits, and timeout uncertainty (#8)', () => {
    expect(formatFriendsRefusal({ error: 'limit', retry_after: 120 }, t, { context: 'find' })).toBe(
      '查得太频繁了，请约 2 分钟后再试。',
    );
    expect(formatFriendsRefusal({ error: 'later' }, t, { context: 'remove' })).toBe(
      '没有移除，再试一次。',
    );
    expect(formatFriendsRefusal({ error: 'later' }, t, { context: 'withdraw' })).toBe(
      '没有撤回，再试一次。',
    );
    expect(formatFriendsRefusal({ error: 'later' }, t, { context: 'block' })).toBe(
      '没有拉黑，再试一次。',
    );
    expect(formatFriendsRefusal({ error: 'later' }, t, { context: 'unblock' })).toBe(
      '没有取消拉黑，再试一次。',
    );
    expect(formatFriendsRefusal({ error: 'later' }, t, { context: 'remove', timedOut: true })).toBe(
      '没有收到回应，不知道有没有生效。',
    );
    expect(formatFriendsRefusal({ error: 'changed' }, t, { context: 'edit' })).toBe(
      '这条记录刚刚变了。',
    );
  });

  it('parses bare YYYY-MM-DD as a local calendar day and shows the year when different from now (#13)', () => {
    // Bare date must always stay day 20 (never UTC midnight shifted back to 19 in negative UTC offsets).
    const sameYear = formatShortLocalDate('2026-12-20', 'en', NOW);
    expect(sameYear).toContain('20');
    expect(sameYear).not.toContain('2026');

    const prevYear = formatShortLocalDate('2025-12-20', 'en', NOW);
    expect(prevYear).toContain('20');
    expect(prevYear).toContain('2025');

    const prevYearZh = formatShortLocalDate('2025-12-20', 'zh', NOW);
    expect(prevYearZh).toBe('2025 年 12 月 20 日');
    expect(formatShortLocalDate('2026-12-01', 'zh', NOW)).toBe('12 月 1 日');
    expect(prevYearZh).toContain('2025');
    expect(prevYearZh).toContain('20');
  });

  it('counts local expiry days from exact UTC gone_at in Asia/Shanghai (23:00Z -> next local day) and falls back to gone_on (#3)', () => {
    const prevTz = process.env.TZ;
    process.env.TZ = 'Asia/Shanghai';
    try {
      // 2026-12-25T04:00:00Z = 2026-12-25 12:00 CST; 2026-12-25T23:00:00Z = 2026-12-26 07:00 CST (+1 local day).
      const nowNoonCst = Date.parse('2026-12-25T04:00:00Z');
      expect(new Date('2026-12-25T23:00:00Z').getDate()).toBe(26);
      expect(daysUntilExpiry('2026-12-25T23:00:00Z', '2026-12-25', nowNoonCst)).toBe(1);
      // Without gone_at, bare UTC date 2026-12-25 falls back to local date comparison (0 days -> null).
      expect(daysUntilExpiry(null, '2026-12-25', nowNoonCst)).toBeNull();
      expect(daysUntilExpiry(null, '2026-12-28', nowNoonCst)).toBe(3);
    } finally {
      if (prevTz === undefined) {
        delete process.env.TZ;
      } else {
        process.env.TZ = prevTz;
      }
    }
  });
});
