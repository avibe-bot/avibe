// 余额 (approved by the owner 2026-12-24; shipped): what a balance row opens. A relay with its wallet,
// with keys that have limits instead, and after a read that failed; and the block in a direct source's
// own detail, with a vendor that tells no balance beside it. Every figure is made up.
import { RelayBalance, SourceBalance } from '@/components/settings/models/Balance';
import { modelsApi } from '@/components/settings/models/modelsApi';
import { readyRegion } from '@/components/settings/models/regionRead';
import type { BalanceAccount, BalanceSource, BalanceSummary, Source, UsageReport } from '@/components/settings/models/types';
import type { BalanceRead } from '@/components/settings/models/useBalance';

import { SettingsModelsPage } from '@/components/settings/models/SettingsModelsPage';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import { at, baseApi, deepseek, demoAgents, hubApi, ok } from './fixtures';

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
// One key was refused days ago, another still answers: the old wallet keeps its own age.
const mixed: BalanceAccount = {
  ...wallet,
  balances: wallet.balances.map((item) => ({ ...item, state: 'stale' as const, fetched_at: at(-60 * 24 * 3), source_ids: ['src_claude'] })),
  sources: [
    { ...claude, state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-60 * 24 * 3) },
    { ...gpt, basis: 'key_limit', expiry_known: true, limits: [{ period: '1d', limit: 20, used: 1.4, remaining: 18.6, used_pct: 7, resets_at: null }] },
  ],
};
const direct: BalanceAccount = {
  ...wallet, id: 'bal_0000000000000002', kind: 'direct', host: 'api.deepseek.com', display_name: 'DeepSeek',
  balances: [{
    currency: 'CNY', amount: 86.4, topped_up: 80, granted: 6.4, daily_fall: 38.4, days_left: 2.2, state: 'ok', fetched_at: at(-5), source_ids: ['src_deepseek'],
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
    limits: [{ period: '30d', limit: 100, used: 25.5, remaining: 74.5, used_pct: 25.5, resets_at: null }],
  })],
};

const planStale: BalanceAccount = {
  ...plan, id: 'bal_0000000000000005', state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-180),
  sources: plan.sources.map((source) => ({
    ...source, source_id: 'src_zhipu_old', state: 'stale' as const, error_key: 'models.balance.error.refused', fetched_at: at(-180),
    limits: [{ ...source.limits[0], used_pct: 100 }, { ...source.limits[1], resets_at: at(-20) }],
  })),
};

const summary: BalanceSummary = { refresh_interval_seconds: 300, accounts: [wallet, direct, plan, capped, planStale], unsupported: ['src_xai'] };
const balance: BalanceRead = { read: readyRegion(summary), summary, refreshing: false, failed: false, answered: null, refresh: async () => undefined };
const models = (ids: string[]) => ids.map((id) => ({ id })) as Source['models'];
const sources = [
  { id: 'src_claude', models: models(['claude-opus-5-6', 'claude-fable-5-2', 'claude-opus-5-5', 'claude-haiku-5']) },
  { id: 'src_gpt', models: models(['gpt-6.3-astra', 'gpt-6.3']) },
  { id: 'src_grok', models: models(['grok-5']) },
] as Source[];
const month = {
  sources: [{ source_id: 'src_deepseek', api_cost_usd: 118.2, excluded_tokens: 0 }, { source_id: 'src_xai', api_cost_usd: 42.75, api_cost_lower_bound: true, excluded_tokens: 1200 }],
} as unknown as UsageReport;

const readMonth = () => modelsApi.getUsageSummary('30d');

const panel = 'mx-auto w-full max-w-lg rounded-xl border border-edge bg-popover p-6 shadow-elevation-3';
const relay = (account: BalanceAccount) => () => (
  <div className="p-6"><div className={panel}><RelayBalance account={account} balance={balance} sources={sources} onOpenSource={() => undefined} now={DESIGN_NOW} /></div></div>
);
const sourceBlocks = (ids: string[]) => () => (
  <div className="flex flex-col gap-6 p-6">
    {ids.map((id) => (
      <div key={id} className="mx-auto w-full max-w-2xl overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-3">
        <SourceBalance sourceId={id} balance={balance} readMonth={readMonth} onOpenUsage={() => undefined} now={DESIGN_NOW} />
      </div>
    ))}
  </div>
);
// The block where it stands: in the provider's own detail, opened as a row of 智能 opens it.
const detail = (name: string, width: number, height: number): FrameSpec => ({
  name, title: `余额 · 供应商详情 · ${width}`, width, height, status: 'shipped',
  route: `/settings/models?source=${deepseek.id}`,
  fixtures: settingsFixtures({ ...hubApi({ agents: demoAgents }), '/api/models/balance': ok({ balance: summary }), '/api/models/usage': ok({ usage: { sources: [{ source_id: deepseek.id, api_cost_usd: 118.2, excluded_tokens: 0 }] } }) }),
  render: settingsPage('models', <SettingsModelsPage />),
});
const both = (name: string, title: string, height: number, render: FrameSpec['render'], fixtures: FrameSpec['fixtures'] = { api: baseApi }): FrameSpec[] => [
  { name, title: `余额 · ${title}`, width: 720, height, status: 'shipped', fixtures, render },
  { name: `${name}-phone`, title: `余额 · ${title} · 手机`, width: 390, height, status: 'shipped', fixtures, render },
];

const usageFixture = { api: { ...baseApi, '/api/models/usage': ok({ usage: month }) } };

const designFrames = frames([
  ...both('relay', '中转站', 560, relay(wallet)),
  ...both('relay-limits', '密钥有限额', 640, relay(limits)),
  ...both('relay-stale', '没查到', 640, relay(stale)),
  ...both('relay-mixed', '一把密钥被拒', 640, relay(mixed)),
  ...both('direct', '直连的供应商', 420, sourceBlocks(['src_deepseek', 'src_xai']), usageFixture),
  ...both('direct-limits', '直连的供应商只报限额', 720, sourceBlocks(['src_zhipu', 'src_openrouter']), usageFixture),
  ...both('direct-limits-stale', '直连的供应商只报限额 · 没查到', 420, sourceBlocks(['src_zhipu_old']), usageFixture),
  detail('detail', 1280, 860),
  detail('detail-phone', 390, 844),
  detail('detail-phone-short', 375, 667),
]);

export default designFrames;
