import { afterEach, describe, expect, it, vi } from 'vitest';
import i18next from 'i18next';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { BotCard } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';

import {
  ONE_DAY_MS,
  allWaitsPath,
  buildPartnerListRows,
  contactCardPath,
  createGatheredRefresh,
  partnerChatPath,
  partnerRunningPath,
  partnerSettingsPath,
  partnerWaitsPath,
  resolvePartnerCardModel,
  resolvePartnerRowLine,
  resolveWaitsRowSummary,
  selectNewerActivity,
} from './contactsModel';

function createT(lng: 'zh' | 'en') {
  const instance = i18next.createInstance();
  void instance.init({
    lng,
    resources: { zh: { translation: zh }, en: { translation: en } },
    interpolation: { escapeValue: false },
  });
  return instance.t.bind(instance);
}

const NOW = Date.parse('2026-12-24T08:20:00Z');

const makeBot = (overrides: Partial<Bot> = {}): Bot => ({
  handle: 'release',
  display_name: '发布负责人',
  avatar: { kind: 'emoji', emoji: '🚀', hue: 262 },
  role: '版本发布与验收',
  agent_name: 'release',
  session_id: 'ses_release',
  builtin: false,
  hide_details: true,
  ...overrides,
});

afterEach(() => {
  vi.useRealTimers();
});

describe('contactsModel: partner row secondary line (book-rows)', () => {
  const tZh = createT('zh');
  const tEn = createT('en');

  it('shows failed last Turn in red, taking precedence over own line and role', () => {
    const bot = makeBot({
      line: '正在核对候选版清单',
      line_set_at: new Date(NOW - 10 * 60_000).toISOString(),
      last_turn_failed: true,
    });
    expect(resolvePartnerRowLine(bot, tZh, NOW)).toEqual({
      text: '上一轮出错了',
      tone: 'failed',
    });
    expect(resolvePartnerRowLine(bot, tEn, NOW)).toEqual({
      text: 'Last turn failed',
      tone: 'failed',
    });
  });

  it('shows own line collapsed to a single plain-text line without age prefix when under a day old', () => {
    const bot = makeBot({
      line: '等验收报告回信\n[点击这里](https://example.com) **粗体**',
      line_set_at: new Date(NOW - 4 * 60 * 60_000).toISOString(),
    });
    expect(resolvePartnerRowLine(bot, tZh, NOW)).toEqual({
      text: '等验收报告回信 [点击这里](https://example.com) **粗体**',
      tone: 'default',
    });
  });

  it('shows the role once the own line is a day old, in the row and on the card', () => {
    const bot = makeBot({
      handle: 'main',
      builtin: true,
      line: '整理本周发布清单与回归记录',
      line_set_at: new Date(NOW - 5 * ONE_DAY_MS).toISOString(),
    });
    const role = resolvePartnerRowLine({ ...bot, line: null }, tZh, NOW);
    expect(role?.text).toBeTruthy();
    expect(resolvePartnerRowLine(bot, tZh, NOW)).toEqual(role);
    const doing = (age: number) => {
      const partner = { ...bot, line_set_at: new Date(NOW - age).toISOString() };
      return [
        resolvePartnerRowLine(partner, tZh, NOW)?.text,
        resolvePartnerCardModel({ partner, card: null, canEditSettings: true, canReadWaits: true, canReadRunning: true, t: tZh, now: NOW })?.doing?.text,
      ];
    };
    expect(doing(ONE_DAY_MS - 1)).toEqual([bot.line, bot.line]);
    expect(doing(ONE_DAY_MS)).toEqual([role?.text, undefined]);
  });

  it('gives what it has in hand a row each, five at once, and hides none for its age', () => {
    const at = (age: number) => new Date(NOW - age).toISOString();
    const matters = [
      ...['a', 'b', 'c', 'd', 'e', 'f'].map((name, n) => ({ name, line: `${name} waits\nfor him`, set_at: at((n + 1) * 60_000) })),
      { name: 'old', line: '', set_at: at(ONE_DAY_MS) },
    ];
    const card = (list: typeof matters) => resolvePartnerCardModel({
      partner: makeBot({ line: 'a · b', line_set_at: at(0), matters: list }),
      card: null, canEditSettings: true, canReadWaits: true, canReadRunning: true, t: tZh, now: NOW,
    });
    const model = card(matters);
    expect(model?.doing).toBeNull();
    expect(model?.matters?.shown).toBe(5);
    expect(model?.matters?.items.map((item) => item.name)).toEqual(matters.map((item) => item.name));
    expect(model?.matters?.items[0]).toEqual({ name: 'a', line: 'a waits for him', when: '1 分钟前' });
    expect(card(matters.slice(-1))?.matters).toMatchObject({ shown: 1, items: [{ name: 'old', when: '1 天前' }] });
    // Nor in the list, where the line holds their names.
    const row = (list: typeof matters) =>
      resolvePartnerRowLine(makeBot({ line: '报价', line_set_at: at(2 * ONE_DAY_MS), matters: list }), tZh, NOW)?.text;
    expect([row(matters.slice(-1)), row([])]).toEqual(['报价', '版本发布与验收']);
    // With nothing in hand by name its own line stands there as before.
    expect(card([])).toMatchObject({ matters: null, doing: { text: 'a · b' } });
  });

  it('falls back to role when own line is missing or blank, and omits role (including mainRole) for viewers', () => {
    expect(resolvePartnerRowLine(makeBot({ line: null }), tZh, NOW)).toEqual({
      text: '版本发布与验收',
      tone: 'default',
    });
    expect(resolvePartnerRowLine(makeBot({ line: '   ' }), tZh, NOW)).toEqual({
      text: '版本发布与验收',
      tone: 'default',
    });
    expect(resolvePartnerRowLine(makeBot({ line: null, role: '' }), tZh, NOW)).toBeNull();
    // Viewer without keys (or non-owner roster omitting role): name and face alone, also for main partner
    expect(
      resolvePartnerRowLine(makeBot({ handle: 'main', builtin: true, line: null, role: '' }), tZh, NOW),
    ).toBeNull();
    expect(
      resolvePartnerRowLine(
        makeBot({ handle: 'main', builtin: true, line: null, role: 'First point of contact' }),
        tZh,
        NOW,
        { includeRole: false },
      ),
    ).toBeNull();
  });
});

describe('contactsModel: waits row (book & book-first-day)', () => {
  const tZh = createT('zh');

  it('formats waits row and treats missing counts as unknown (undefined), never "0" or "没有", and says nothing of failing timers', () => {
    expect(resolveWaitsRowSummary({ waiting: 274, problem: 2 }, true, tZh)).toEqual({
      value: '274',
      href: '/harness',
      loading: false,
    });
    expect(resolveWaitsRowSummary({ waiting: 0, problem: 0 }, true, tZh)).toEqual({
      value: '没有',
      href: '/harness',
      loading: false,
    });
    expect(resolveWaitsRowSummary({ waiting: null, problem: null }, true, tZh)).toEqual({
      value: undefined,
      href: '/harness',
      loading: false,
    });
    expect(resolveWaitsRowSummary(null, true, tZh, { loading: true })).toEqual({
      value: undefined,
      href: '/harness',
      loading: true,
    });
    expect(resolveWaitsRowSummary({ waiting: 10, problem: 1 }, false, tZh)).toBeNull();
  });
});

describe('contactsModel: partner card (partner-card)', () => {
  const tZh = createT('zh');
  const tEn = createT('en');

  it('builds links, preserves partner identity when card omits identity fields, hides interrupt when null, and respects rights', () => {
    const partner = makeBot();
    const card: BotCard = {
      handle: partner.handle,
      session_id: partner.session_id,
      line: '等安装包验收报告。\n通过后立刻发布。',
      line_set_at: new Date(NOW - 4 * 60 * 60_000).toISOString(),
      last_turn_failed: false,
      last_turn_error: null,
      when: null,
      waits: [
        {
          kind: 'task',
          id: 't1',
          name: '每日回归巡检',
          owner: { session_id: 'ses_release', title: '发布负责人', handle: 'release', deleted: false },
          lifecycle_state: 'waiting',
          health: 'healthy',
          consecutive_failures: 0,
          problem: false,
          next_run_at: new Date(NOW + 3600_000).toISOString(),
          waiting_since: null,
          finished_at: null,
          runtime: null,
        },
      ],
      wait_count: 14,
      running_count: 3,
      directory: '/Users/demo/.avibe/bots/release',
    };

    const ownerModel = resolvePartnerCardModel({
      partner,
      card,
      canEditSettings: true,
      canReadRole: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });

    expect(ownerModel.displayName).toBe('发布负责人');
    expect(ownerModel.avatar).toEqual(partner.avatar);
    expect(ownerModel.role).toBe('版本发布与验收');
    expect(ownerModel.conversationHref).toBe('/chat/ses_release');
    expect(ownerModel.settingsHref).toBe('/agents?agent=release');
    expect(ownerModel.failedTurn).toBeNull();
    expect(ownerModel.doing).toEqual({
      text: '等安装包验收报告。\n通过后立刻发布。',
      when: '4 小时前',
    });
    expect(ownerModel.interrupt).toBeNull();
    expect(ownerModel.waits).toEqual({
      items: card.waits,
      total: 14,
      allHref: '/harness?owner=ses_release',
    });
    expect(ownerModel.running).toEqual({
      count: 3,
      href: '/agents?tab=running&from=release',
    });

    // Unreachable controller (running_count: null) hides the running row
    const offlineModel = resolvePartnerCardModel({
      partner,
      card: { ...card, running_count: null },
      canEditSettings: true,
      canReadRole: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(offlineModel.running).toBeNull();

    // Viewer without keys: no settings, no role (even for main partner), no waits, no running
    const viewerMain = resolvePartnerCardModel({
      partner: makeBot({ handle: 'main', builtin: true, display_name: '', role: 'First point of contact' }),
      card: { handle: 'main', session_id: 'ses_main', when: null },
      canEditSettings: false,
      canReadRole: false,
      canReadWaits: false,
      canReadRunning: false,
      t: tZh,
      now: NOW,
    });
    expect(viewerMain.displayName).toBe('歪比');
    expect(viewerMain.role).toBeNull();
    expect(viewerMain.settingsHref).toBeNull();
    expect(viewerMain.waits).toBeNull();
    expect(viewerMain.running).toBeNull();
  });

  it('maps failed last turn text, known chat error codes, and generic fallback without raw code brackets', () => {
    const partner = makeBot({
      last_turn_failed: true,
      last_turn_error: { text: '模型网关返回 429，请求超限。', at: new Date(NOW - 5 * 60_000).toISOString() },
    });

    expect(
      resolvePartnerCardModel({
        partner,
        canEditSettings: true,
        canReadWaits: true,
        canReadRunning: true,
        t: tZh,
        now: NOW,
      }).failedTurn,
    ).toEqual({
      message: '模型网关返回 429，请求超限。',
      when: '5 分钟前',
    });

    // Known chat error code -> localized chat copy
    expect(
      resolvePartnerCardModel({
        partner: makeBot({
          last_turn_failed: true,
          last_turn_error: { code: 'credential_expired', at: null },
        }),
        canEditSettings: true,
        canReadWaits: true,
        canReadRunning: true,
        t: tZh,
        now: NOW,
      }).failedTurn,
    ).toEqual({
      message: '凭据已过期',
      when: null,
    });

    expect(
      resolvePartnerCardModel({
        partner: makeBot({
          last_turn_failed: true,
          last_turn_error: { code: 'engine_down', at: null },
        }),
        canEditSettings: true,
        canReadWaits: true,
        canReadRunning: true,
        t: tEn,
        now: NOW,
      }).failedTurn,
    ).toEqual({
      message: en.settings.models.routing.errorReason.engine_down,
      when: null,
    });

    // Unknown code -> generic fallback, never raw code in brackets
    expect(
      resolvePartnerCardModel({
        partner: makeBot({
          last_turn_failed: true,
          last_turn_error: { code: 'unmapped_future_code', at: null },
        }),
        canEditSettings: true,
        canReadWaits: true,
        canReadRunning: true,
        t: tZh,
        now: NOW,
      }).failedTurn,
    ).toEqual({
      message: '上一轮出错了',
      when: null,
    });

    // Recovers when server reports last_turn_failed: false
    expect(
      resolvePartnerCardModel({
        partner,
        card: { handle: partner.handle, session_id: partner.session_id, when: null, last_turn_failed: false, last_turn_error: null },
        canEditSettings: true,
        canReadWaits: true,
        canReadRunning: true,
        t: tZh,
        now: NOW,
      }).failedTurn,
    ).toBeNull();
  });

  it('encodes all target routes cleanly', () => {
    expect(contactCardPath('release')).toBe('/contacts/release');
    expect(partnerChatPath({ session_id: 'ses_release' })).toBe('/chat/ses_release');
    expect(partnerSettingsPath('release')).toBe('/agents?agent=release');
    expect(allWaitsPath()).toBe('/harness');
    expect(partnerWaitsPath('ses_release')).toBe('/harness?owner=ses_release');
    expect(partnerRunningPath('release')).toBe('/agents?tab=running&from=release');
  });
});

describe('createGatheredRefresh', () => {
  it('coalesces 50 events in 1 second into a single read and caps continuous storms to at most once per 5 seconds', () => {
    vi.useFakeTimers();
    let hidden = false;
    const run = vi.fn();
    const gather = createGatheredRefresh(run, {
      intervalMs: 5_000,
      settleMs: 250,
      isHidden: () => hidden,
      now: () => Date.now(),
    });

    // 50 events over 1 second (20 ms apart) -> 1 trailing read
    for (let i = 0; i < 50; i += 1) {
      gather.request();
      vi.advanceTimersByTime(20);
    }
    expect(run).toHaveBeenCalledTimes(0);
    vi.advanceTimersByTime(250);
    expect(run).toHaveBeenCalledTimes(1);

    // Events arriving during the 5s cooldown wait until 5s have elapsed, then fire once after the last event
    vi.advanceTimersByTime(500);
    gather.request();
    vi.advanceTimersByTime(4_000);
    expect(run).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(500);
    expect(run).toHaveBeenCalledTimes(2);

    // While hidden, no reads run; returning visible fires one read
    hidden = true;
    for (let i = 0; i < 10; i += 1) {
      gather.request();
      vi.advanceTimersByTime(1_000);
    }
    expect(run).toHaveBeenCalledTimes(2);
    hidden = false;
    gather.onVisible(false);
    expect(run).toHaveBeenCalledTimes(3);

    gather.dispose();
  });
});

describe('selectNewerActivity: row and card agree on the newer read', () => {
  const tZh = createT('zh');

  it('prefers the newer card over an older roster on both list row and partner card', () => {
    const partner = makeBot({
      line: '旧近况',
      line_set_at: new Date(NOW - 30 * 60_000).toISOString(),
      last_turn_failed: false,
      last_turn_error: null,
    });
    const newerCard = {
      card: {
        handle: 'release',
        session_id: 'ses_release',
        when: null as null,
        line: '旧近况',
        line_set_at: partner.line_set_at,
        last_turn_failed: true,
        last_turn_error: { text: '上游失败', at: new Date(NOW - 60_000).toISOString() },
      },
      requestedOrder: 5,
    };

    const rows = buildPartnerListRows([partner], tZh, NOW, {
      rosterReadOrder: 2,
      cardsByHandle: { release: newerCard },
    });
    expect(rows[0].line).toEqual({ text: '上一轮出错了', tone: 'failed' });

    const cardModel = resolvePartnerCardModel({
      partner,
      cardEntry: newerCard,
      rosterReadOrder: 2,
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(cardModel.failedTurn?.message).toBe('上游失败');
  });

  it('prefers a newer roster over a stale cached card on both list row and partner card', () => {
    const newerPartner = makeBot({
      line: '最新近况',
      line_set_at: new Date(NOW - 60_000).toISOString(),
      last_turn_failed: false,
      last_turn_error: null,
    });
    const staleCard = {
      card: {
        handle: 'release',
        session_id: 'ses_release',
        when: null as null,
        line: '旧近况',
        line_set_at: new Date(NOW - 60 * 60_000).toISOString(),
        last_turn_failed: true,
        last_turn_error: { text: '旧报错', at: new Date(NOW - 30 * 60_000).toISOString() },
      },
      requestedOrder: 3,
    };

    expect(selectNewerActivity(newerPartner, 7, staleCard).last_turn_failed).toBe(false);
    const rows = buildPartnerListRows([newerPartner], tZh, NOW, {
      rosterReadOrder: 7,
      cardsByHandle: { release: staleCard },
    });
    expect(rows[0].line).toEqual({ text: '最新近况', tone: 'default' });

    const cardModel = resolvePartnerCardModel({
      partner: newerPartner,
      cardEntry: staleCard,
      rosterReadOrder: 7,
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(cardModel.failedTurn).toBeNull();
    expect(cardModel.doing?.text).toBe('最新近况');
  });
});
