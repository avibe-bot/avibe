// 余额 (approved by the owner 2026-12-24; shipped): the page a balance row opens, at its own address.
// A relay with its wallet, with a key that has limits, after a read that failed, and with one key refused;
// and a provider asked directly, one that tells limits only, and one that tells nothing. Every figure is made up.
import { Route, Routes } from 'react-router-dom';

import { BalancePage } from '@/components/settings/models/BalancePage';
import type { BalanceAccount, BalanceSource, BalanceSummary, Source, UsageReport } from '@/components/settings/models/types';

import { frames, type FrameSpec } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { at, baseApi, ok } from './fixtures';

const key = (over: Partial<BalanceSource> & Pick<BalanceSource, 'source_id' | 'display_name' | 'vendor'>): BalanceSource => ({
  state: 'ok', error_key: null, fetched_at: at(-5), basis: 'balance', limits: [], expires_at: null, expiry_known: false,
  currency: 'USD', today_spend: 0, month_spend: 0, ...over,
});
const claude = key({ source_id: 'src_claude', display_name: 'Claude', vendor: 'anthropic', today_spend: 6.12, month_spend: 214.5 });
const gpt = key({ source_id: 'src_gpt', display_name: 'GPT', vendor: 'openai', today_spend: 1.4, month_spend: 88.02 });
const grok = key({ source_id: 'src_grok', display_name: 'Grok', vendor: 'xai', month_spend: 3.75 });

const wallet: BalanceAccount = {
  id: 'bal_0000000000000001', kind: 'relay', host: 'relay.example.com', display_name: null, state: 'ok', error_key: null, fetched_at: at(-5),
  balances: [{
    currency: 'USD', amount: 128.4, topped_up: null, granted: null, daily_fall: 14.2, days_left: 9, state: 'ok', fetched_at: at(-5),
    source_ids: ['src_claude', 'src_gpt', 'src_grok'],
  }],
  sources: [claude, gpt, grok],
};
const limits: BalanceAccount = {
  ...wallet,
  balances: [],
  sources: [{
    ...claude, basis: 'key_limit', expiry_known: true, expires_at: at(60 * 24 * 5),
    limits: [
      { period: '5h', limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at: at(95) },
      { period: '7d', limit: 50, used: 41, remaining: 9, used_pct: 82, resets_at: at(60 * 50) },
      { period: '30d', limit: null, used: 55.5, remaining: null, used_pct: null, resets_at: null },
    ],
  }],
};
const stale: BalanceAccount = {
  ...wallet, state: 'stale', error_key: 'models.balance.error.unavailable', fetched_at: at(-180),
  balances: wallet.balances.map((item) => ({ ...item, state: 'stale' as const, fetched_at: at(-180) })),
  sources: wallet.sources.map((source) => ({ ...source, state: 'stale' as const, error_key: 'models.balance.error.unavailable', fetched_at: at(-180) })),
};
// Two keys with limits of their own, and one of the three on the wallet refused: the others still tell it, so it is fresh.
const keys: BalanceAccount = {
  ...wallet,
  balances: wallet.balances.map((item) => ({ ...item, source_ids: ['src_grok', 'src_deepseek'] })),
  sources: [
    { ...claude, basis: 'key_limit', expiry_known: true, expires_at: at(60 * 24 * 67), limits: [
      { period: '5h', limit: 10, used: 1.2, remaining: 8.8, used_pct: 12, resets_at: at(210) },
      { period: '1d', limit: 20, used: 7.6, remaining: 12.4, used_pct: 38, resets_at: at(60 * 10) },
    ] },
    { ...gpt, basis: 'key_limit', expiry_known: true, limits: [{ period: '7d', limit: 50, used: 29.5, remaining: 20.5, used_pct: 59, resets_at: at(60 * 50) }] },
    grok,
    { ...key({ source_id: 'src_deepseek', display_name: 'DeepSeek', vendor: 'deepseek' }), state: 'error', error_key: 'models.balance.error.refused', fetched_at: null, basis: null },
  ],
};
// The only key of a relay, refused three days ago.
const refused: BalanceAccount = {
  ...wallet, state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-60 * 24 * 3),
  balances: wallet.balances.map((item) => ({ ...item, state: 'stale' as const, fetched_at: at(-60 * 24 * 3), source_ids: ['src_claude'] })),
  sources: [{ ...claude, state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-60 * 24 * 3) }],
};
const direct: BalanceAccount = {
  ...wallet, id: 'bal_0000000000000002', kind: 'direct', host: 'api.deepseek.com', display_name: 'DeepSeek',
  balances: [{
    currency: 'CNY', amount: 86.4, topped_up: 80, granted: 6.4, daily_fall: 38.4, days_left: 2.2, pace_days: 7, state: 'ok', fetched_at: at(-5), source_ids: ['src_deepseek'],
  }, {
    currency: 'USD', amount: 12, topped_up: 12, granted: 0, daily_fall: null, days_left: null, state: 'ok', fetched_at: at(-5), source_ids: ['src_deepseek'],
  }],
  sources: [key({ source_id: 'src_deepseek', display_name: 'DeepSeek', vendor: 'deepseek', currency: null, today_spend: null, month_spend: null })],
};

// A coding plan tells shares of its windows; OpenRouter tells this key's cap. Neither tells a balance.
const plan: BalanceAccount = {
  ...direct, id: 'bal_0000000000000003', host: 'open.bigmodel.cn', display_name: '智谱', balances: [],
  sources: [key({
    source_id: 'src_zhipu', display_name: '智谱', vendor: 'zhipuai', basis: 'plan', currency: null, today_spend: null, month_spend: null,
    limits: [
      { period: '5h', limit: null, used: null, remaining: null, used_pct: 38, resets_at: at(130) },
      { period: '7d', limit: null, used: null, remaining: null, used_pct: 86, resets_at: at(60 * 70) },
    ],
  })],
};
const capped: BalanceAccount = {
  ...direct, id: 'bal_0000000000000004', host: 'openrouter.ai', display_name: 'OpenRouter', balances: [],
  sources: [key({
    source_id: 'src_openrouter', display_name: 'OpenRouter', vendor: 'openrouter', basis: 'key_limit', expiry_known: true, today_spend: 1.2, month_spend: null,
    limits: [{ period: 'total', limit: 100, used: 25.5, remaining: 74.5, used_pct: 25.5, resets_at: null }],
  })],
};

const planStale: BalanceAccount = {
  ...plan, id: 'bal_0000000000000005', state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-180),
  sources: plan.sources.map((source) => ({
    ...source, source_id: 'src_zhipu_old', state: 'stale' as const, error_key: 'models.balance.error.refused', fetched_at: at(-180),
    limits: [{ ...source.limits[0], used_pct: 100 }, { ...source.limits[1], resets_at: at(-20) }],
  })),
};

const models = (ids: string[]) => ids.map((id) => ({ id })) as Source['models'];
const sources = [
  { id: 'src_claude', models: models(['claude-opus-5-6', 'claude-fable-5-2', 'claude-opus-5-5', 'claude-haiku-5']) },
  { id: 'src_gpt', models: models(['gpt-6.3-astra', 'gpt-6.3']) },
  { id: 'src_grok', models: models(['grok-5']) },
  { id: 'src_xai', display_name: 'xAI', vendor: 'xai', base_url: null, models: models(['grok-5']) },
] as Source[];
const month = {
  sources: [{ source_id: 'src_deepseek', api_cost_usd: 118.2, excluded_tokens: 0 }, { source_id: 'src_xai', api_cost_usd: 42.75, excluded_tokens: 0 }],
} as unknown as UsageReport;
const balanceApi = (accounts: BalanceAccount[]) => ({
  ...baseApi,
  '/api/models/balance': ok({ balance: { refresh_interval_seconds: 300, accounts, unsupported: ['src_xai'] } satisfies BalanceSummary }),
  '/api/models/usage': ok({ usage: month }),
  '/api/models/sources': ok({ sources }),
});

/** No saved language, so the phone shell keeps the frame's (zh or en) rather than adopting zh. */
const anyLanguage = { ...settingsConfig, language: undefined };
/** One account at its own address, as a row of 智能 opens it. */
const at390 = (name: string, title: string, id: string, accounts: BalanceAccount[], height = 844): FrameSpec => ({
  name: `${name}-phone`, title: `余额 · ${title} · 手机`, width: 390, height, status: 'shipped', route: `/balance/${id}`,
  fixtures: workbenchFixtures({ ...balanceApi(accounts), '/api/config': anyLanguage }), render: phoneShell('/balance/:id', <BalancePage />),
});
const wide = (name: string, title: string, id: string, accounts: BalanceAccount[], height = 720): FrameSpec => ({
  name, title: `余额 · ${title}`, width: 1192, height, status: 'shipped', route: `/balance/${id}`,
  fixtures: workbenchFixtures(balanceApi(accounts)), render: consolePage(<Routes><Route path="/balance/:id" element={<BalancePage />} /></Routes>),
});

const designFrames = frames([
  at390('relay', '中转站', wallet.id, [wallet]),
  wide('relay', '中转站', wallet.id, [wallet]),
  at390('relay-limits', '中转站，密钥有限额', limits.id, [limits]),
  at390('relay-stale', '中转站，没查到', stale.id, [stale]),
  at390('relay-keys', '中转站，几把密钥，一把被拒', keys.id, [keys], 1280),
  at390('relay-refused', '中转站，唯一的密钥被拒', refused.id, [refused]),
  at390('direct', '直连的供应商', direct.id, [direct]),
  wide('direct', '直连的供应商', direct.id, [direct]),
  at390('direct-none', '不提供余额查询的供应商', 'src_xai', []),
  at390('direct-limits', '直连的供应商只报限额', plan.id, [plan]),
  at390('direct-cap', '直连的供应商只报这把密钥的上限', capped.id, [capped]),
  at390('direct-limits-stale', '直连的供应商只报限额，没查到', planStale.id, [planStale]),
]);

export default designFrames;
