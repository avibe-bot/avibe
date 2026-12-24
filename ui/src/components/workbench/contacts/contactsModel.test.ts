import { describe, expect, it } from 'vitest';
import i18next from 'i18next';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { BotCard } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';

import {
  ONE_DAY_MS,
  allWaitsPath,
  contactCardPath,
  partnerChatPath,
  partnerRunningPath,
  partnerSettingsPath,
  partnerWaitsPath,
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolvePartnerRowLine,
  resolveWaitsRowSummary,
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

  it('prefixes age in front of own line when older than a day (book scene example)', () => {
    const bot = makeBot({
      handle: 'main',
      builtin: true,
      line: '整理本周发布清单与回归记录',
      line_set_at: new Date(NOW - 5 * ONE_DAY_MS).toISOString(),
    });
    expect(resolvePartnerRowLine(bot, tZh, NOW)).toEqual({
      text: '5 天前 · 整理本周发布清单与回归记录',
      tone: 'default',
    });
    expect(resolvePartnerRowLine(bot, tEn, NOW)).toEqual({
      text: '5d ago · 整理本周发布清单与回归记录',
      tone: 'default',
    });
  });

  it('falls back to role when own line is missing or blank, and to null when role is also empty', () => {
    expect(resolvePartnerRowLine(makeBot({ line: null }), tZh, NOW)).toEqual({
      text: '版本发布与验收',
      tone: 'default',
    });
    expect(resolvePartnerRowLine(makeBot({ line: '   ' }), tZh, NOW)).toEqual({
      text: '版本发布与验收',
      tone: 'default',
    });
    expect(resolvePartnerRowLine(makeBot({ line: null, role: '' }), tZh, NOW)).toBeNull();
  });
});

describe('contactsModel: header sentence and waits row (book & book-first-day)', () => {
  const tZh = createT('zh');
  const tEn = createT('en');

  it('shows problem count sentence only when readable and > 0, never "没有陌生人来信。"', () => {
    expect(resolveContactsHeaderState({ waiting: 12, problem: 2 }, true, tZh)).toBe('2 个定时出了问题');
    expect(resolveContactsHeaderState({ waiting: 12, problem: 1 }, true, tEn)).toBe('1 timer failing');
    expect(resolveContactsHeaderState({ waiting: 12, problem: 2 }, true, tEn)).toBe('2 timers failing');
    expect(resolveContactsHeaderState({ waiting: 12, problem: 0 }, true, tZh)).toBeUndefined();
    expect(resolveContactsHeaderState({ waiting: 0, problem: 0 }, true, tZh)).toBeUndefined();
    expect(resolveContactsHeaderState({ waiting: null, problem: null }, true, tZh)).toBeUndefined();
    expect(resolveContactsHeaderState(null, true, tZh)).toBeUndefined();
    expect(resolveContactsHeaderState({ waiting: 12, problem: 2 }, false, tZh)).toBeUndefined();
  });

  it('formats waits row and treats missing counts as unknown (undefined), never "0" or "没有"', () => {
    expect(resolveWaitsRowSummary({ waiting: 274, problem: 2 }, true, tZh)).toEqual({
      alert: '2 个出了问题',
      value: '274',
      href: '/harness',
      loading: false,
    });
    expect(resolveWaitsRowSummary({ waiting: 0, problem: 0 }, true, tZh)).toEqual({
      alert: undefined,
      value: '没有',
      href: '/harness',
      loading: false,
    });
    expect(resolveWaitsRowSummary({ waiting: null, problem: null }, true, tZh)).toEqual({
      alert: undefined,
      value: undefined,
      href: '/harness',
      loading: false,
    });
    expect(resolveWaitsRowSummary(null, true, tZh, { loading: true })).toEqual({
      alert: undefined,
      value: undefined,
      href: '/harness',
      loading: true,
    });
    expect(resolveWaitsRowSummary({ waiting: 10, problem: 1 }, false, tZh)).toBeNull();
  });
});

describe('contactsModel: partner card (partner-card)', () => {
  const tZh = createT('zh');

  it('builds links, doing text, hides interrupt when null, and respects owner/waits/running rights', () => {
    const partner = makeBot();
    const card: BotCard = {
      ...partner,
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
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });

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

    const viewerModel = resolvePartnerCardModel({
      partner,
      card,
      canEditSettings: false,
      canReadWaits: false,
      canReadRunning: false,
      t: tZh,
      now: NOW,
    });
    expect(viewerModel.settingsHref).toBeNull();
    expect(viewerModel.waits).toBeNull();
    expect(viewerModel.running).toBeNull();
  });

  it('surfaces failed last turn error text or code fallback and clears once next turn succeeds', () => {
    const partner = makeBot({
      last_turn_failed: true,
      last_turn_error: { text: '模型网关返回 429，请求超限。', at: new Date(NOW - 5 * 60_000).toISOString() },
    });

    const failedWithText = resolvePartnerCardModel({
      partner,
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(failedWithText.failedTurn).toEqual({
      message: '模型网关返回 429，请求超限。',
      when: '5 分钟前',
    });

    const failedWithCode = resolvePartnerCardModel({
      partner: makeBot({
        last_turn_failed: true,
        last_turn_error: { code: 'provider_timeout', at: null },
      }),
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(failedWithCode.failedTurn).toEqual({
      message: '上一轮出错了（provider_timeout）',
      when: null,
    });

    const recovered = resolvePartnerCardModel({
      partner,
      card: { ...partner, last_turn_failed: false, last_turn_error: null },
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(recovered.failedTurn).toBeNull();
  });

  it('supports both written and empty interrupt forms when enabled', () => {
    const partner = makeBot();
    const written = resolvePartnerCardModel({
      partner,
      card: {
        ...partner,
        when: {
          text: '卡住了或者出了故障，马上找我；别的晚点再说。',
          set_at: new Date(NOW - 2 * ONE_DAY_MS).toISOString(),
        },
      },
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      t: tZh,
      now: NOW,
    });
    expect(written.interrupt).toEqual({
      kind: 'written',
      text: '卡住了或者出了故障，马上找我；别的晚点再说。',
      when: '2 天前',
    });

    const empty = resolvePartnerCardModel({
      partner,
      card: { ...partner, when: null },
      canEditSettings: true,
      canReadWaits: true,
      canReadRunning: true,
      allowEmptyInterrupt: true,
      t: tZh,
      now: NOW,
    });
    expect(empty.interrupt).toEqual({ kind: 'empty' });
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
