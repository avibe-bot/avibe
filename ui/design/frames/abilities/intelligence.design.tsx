// 智能 (Intelligence) — shipped view frames for every scene (ui/design: abilities/intelligence/*).
// Renders `IntelligencePageView` and its exported group components directly with the repo's
// sanitized design cast and example hosts (no real user names, hosts, or sources).
import {
  BalanceRowsGroup,
  GatewayDoorsGroup,
  QuotaRowsGroup,
  deriveBalanceRows,
  deriveQuotaRows,
} from '@/components/workbench/intelligence';
import type { BalanceSummary, QuotaSummary, Source } from '@/components/settings/models/types';
import type { VibeAgentFull } from '@/context/ApiContext';
import type { ModelBotStatus } from '@/lib/apiClient/types';

import { frames } from '../../frame';
import { mainBot } from '../../shell/fixtures';
import { team } from '../../shell/teamFixtures';
import { agentBrief } from '../agents/fixtures';
import { consolePage, workbenchFixtures } from '../workbench/fixtures';
import { IntelligenceScene } from './IntelligenceScene';

// Fixed local instant: Thu Dec 24 2026 18:00.
const NOW = new Date(2026, 11, 24, 18, 0, 0).getTime();
const localIso = (dayOffset: number, hour: number, minute: number) =>
  new Date(2026, 11, 24 + dayOffset, hour, minute, 0).toISOString();
const minutesAgoIso = (minutes: number) => new Date(NOW - minutes * 60_000).toISOString();

const OPUS = 'claude-opus-5-6';
const NEON = 'gemini-4-neon';
const MODEL_LABELS: Record<string, string> = {
  [OPUS]: 'Claude Opus 5.6',
  [NEON]: 'Gemini 4 Neon',
};

const makeModel = (id: string, display_name: string) => ({
  id,
  display_name,
  origin: 'discovered' as const,
  reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
  reasoning_efforts_source: null,
});

const makeSource = (id: string, overrides: Partial<Source> = {}): Source =>
  ({
    id,
    last_discovered_at: null,
    kind: 'api_key',
    vendor: 'anthropic',
    display_name: id,
    protocol: 'anthropic_messages',
    base_url: null,
    supply_channel: 'hub',
    billing: 'metered',
    state: { status: 'active' },
    models: [
      makeModel(OPUS, 'Claude Opus 5.6'),
      makeModel(NEON, 'Gemini 4 Neon'),
    ],
    ...overrides,
  }) as Source;

const HEALTHY_SOURCES: Source[] = Array.from({ length: 9 }, (_, i) =>
  makeSource(`src_${i + 1}`, {
    vendor: i === 2 ? 'gemini' : 'anthropic',
    display_name: i === 2 ? 'Gemini' : `Source ${i + 1}`,
    models: Array.from({ length: i === 0 ? 17 : 2 }, (__, m) =>
      makeModel(
        m === 0 ? OPUS : m === 1 ? NEON : `model-${m}`,
        m === 0 ? 'Claude Opus 5.6' : m === 1 ? 'Gemini 4 Neon' : `Model ${m}`,
      ),
    ),
  }),
);

const FAILING_SOURCES: Source[] = HEALTHY_SOURCES.map((source, index) =>
  index === 2 ? { ...source, state: { status: 'needs_action' } } : source,
);

const HEALTHY_STATUSES: ModelBotStatus[] = [
  { handle: 'main', model: OPUS, reasoning_effort: 'high', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_1', display_name: 'Relay A' }, usual: true },
  { handle: 'cso', model: OPUS, reasoning_effort: 'xhigh', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_1', display_name: 'Relay A' }, usual: true },
  { handle: 'pm', model: NEON, reasoning_effort: 'xhigh', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_2', display_name: 'Relay B' }, usual: true },
  { handle: 'research', model: NEON, reasoning_effort: 'high', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_2', display_name: 'Relay B' }, usual: true },
];

const STOPPED_STATUSES: ModelBotStatus[] = HEALTHY_STATUSES.map((row) =>
  row.model === NEON
    ? {
        ...row,
        state: 'interrupted',
        reason: 'credential_expired',
        action_source: { id: 'src_3', display_name: 'Gemini' },
      }
    : row,
);

const NO_MODEL_STATUSES: ModelBotStatus[] = HEALTHY_STATUSES.map((row) =>
  row.handle === 'pm' ? { ...row, model: null, reasoning_effort: null, state: 'interrupted', reason: 'no_model', current_source: null } : row,
);

const GATEWAY_OFF_STATUSES: ModelBotStatus[] = HEALTHY_STATUSES.map((row) => ({
  ...row, state: 'interrupted', reason: 'hub_disabled', current_source: null,
}));

const QUOTA_GOOD: QuotaSummary = {
  refresh_interval_seconds: 300,
  sources: [
    {
      source_id: 'q_openai',
      vendor: 'openai',
      display_name: 'OpenAI',
      account_label: null,
      plan: 'pro_5x',
      fetched_at: minutesAgoIso(5),
      state: 'ok',
      windows: [{ id: 'w1', kind: 'weekly', label: 'weekly', used_pct: 6, window_seconds: 604800, resets_at: localIso(3, 22, 16) }],
    },
    {
      source_id: 'q_anthropic',
      vendor: 'anthropic',
      display_name: 'Anthropic',
      account_label: null,
      plan: 'team',
      fetched_at: minutesAgoIso(5),
      state: 'ok',
      windows: [{ id: 'w2', kind: 'weekly', label: 'weekly', used_pct: 52, window_seconds: 604800, resets_at: localIso(2, 22, 0) }],
    },
    {
      source_id: 'q_gemini',
      vendor: 'gemini',
      display_name: 'Gemini',
      account_label: null,
      plan: null,
      fetched_at: minutesAgoIso(5),
      state: 'ok',
      windows: [{ id: 'w3', kind: 'weekly', label: 'weekly', used_pct: 61, window_seconds: 604800, resets_at: localIso(5, 12, 26) }],
    },
  ],
};

const QUOTA_EMPTY_GEMINI: QuotaSummary = {
  ...QUOTA_GOOD,
  sources: [
    QUOTA_GOOD.sources[0],
    QUOTA_GOOD.sources[1],
    {
      ...QUOTA_GOOD.sources[2],
      windows: [{ id: 'w3_5h', kind: 'session', label: '5h', used_pct: 100, window_seconds: 18000, resets_at: localIso(0, 19, 5) }],
    },
  ],
};

const QUOTA_REAUTH_GEMINI: QuotaSummary = {
  ...QUOTA_GOOD,
  sources: [
    QUOTA_GOOD.sources[0],
    QUOTA_GOOD.sources[1],
    {
      ...QUOTA_GOOD.sources[2],
      state: 'auth_expired',
      fetched_at: minutesAgoIso(180),
    },
  ],
};

const QUOTA_ALL_FORMS: QuotaSummary = {
  refresh_interval_seconds: 300,
  sources: [
    QUOTA_GOOD.sources[1],
    {
      ...QUOTA_EMPTY_GEMINI.sources[2],
      reset_cards: {
        state: 'ok',
        lock: null,
        cards: [
          { kind: 'session', count: 2, expires_at: null, stated: true, usable: true, blocked: null, blocked_until: null },
        ],
      },
    },
    { ...QUOTA_GOOD.sources[0], display_name: 'Personal', account_label: 'personal@example.com' },
    {
      source_id: 'q_openai_2',
      vendor: 'openai',
      display_name: 'OpenAI',
      account_label: 'work@example.com',
      plan: 'chatgpt_plus',
      fetched_at: minutesAgoIso(5),
      state: 'ok',
      windows: [{ id: 'w4', kind: 'session', label: '5h', used_pct: 29, window_seconds: 18000, resets_at: localIso(0, 21, 40) }],
    },
    {
      source_id: 'q_anth_reauth',
      vendor: 'anthropic',
      display_name: 'Anthropic',
      account_label: 'team@example.com',
      plan: 'max',
      fetched_at: minutesAgoIso(180),
      state: 'auth_expired',
      windows: [{ id: 'w5', kind: 'weekly', label: 'weekly', used_pct: 40, window_seconds: 604800, resets_at: localIso(2, 22, 0) }],
    },
    {
      source_id: 'q_gem_stale',
      vendor: 'gemini',
      display_name: 'Gemini',
      account_label: 'ops@example.com',
      plan: null,
      fetched_at: minutesAgoIso(12),
      state: 'stale',
      windows: [{ id: 'w6', kind: 'weekly', label: 'weekly', used_pct: 61, window_seconds: 604800, resets_at: localIso(5, 12, 26) }],
    },
    {
      source_id: 'q_xai_nodata',
      vendor: 'xai',
      display_name: 'Grok',
      account_label: null,
      plan: null,
      fetched_at: null,
      state: 'unsupported',
      windows: [],
    },
  ],
};

const BALANCE_GOOD: BalanceSummary = {
  refresh_interval_seconds: 300,
  unsupported: [],
  pending: [],
  accounts: [
    {
      id: 'bal_relay_a',
      kind: 'relay',
      host: 'relay.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: minutesAgoIso(5),
      balances: [
        { currency: 'USD', amount: 128.4, topped_up: null, granted: null, daily_fall: 14, days_left: 9.4, state: 'ok', fetched_at: minutesAgoIso(5), source_ids: ['src_1'] },
      ],
      sources: [],
    },
    {
      id: 'bal_relay_b',
      kind: 'relay',
      host: 'relay-b.example.net',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: minutesAgoIso(5),
      balances: [
        { currency: 'USD', amount: 41.07, topped_up: null, granted: null, daily_fall: 1.9, days_left: 21.2, state: 'ok', fetched_at: minutesAgoIso(5), source_ids: ['src_2'] },
      ],
      sources: [],
    },
  ],
};

const BALANCE_LOW: BalanceSummary = {
  refresh_interval_seconds: 300,
  unsupported: [],
  pending: [],
  accounts: [
    {
      id: 'bal_relay_low',
      kind: 'relay',
      host: 'relay.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: minutesAgoIso(5),
      balances: [
        { currency: 'USD', amount: 18.2, topped_up: null, granted: null, daily_fall: 8.5, days_left: 2.1, state: 'ok', fetched_at: minutesAgoIso(5), source_ids: ['src_1'] },
      ],
      sources: [],
    },
    {
      id: 'bal_neg',
      kind: 'direct',
      host: 'api.deepseek.com',
      display_name: 'DeepSeek',
      state: 'ok',
      error_key: null,
      fetched_at: minutesAgoIso(5),
      balances: [
        { currency: 'CNY', amount: -12.5, topped_up: null, granted: null, daily_fall: null, days_left: null, state: 'ok', fetched_at: minutesAgoIso(5), source_ids: ['src_ds'] },
      ],
      sources: [
        { source_id: 'src_ds', display_name: 'DeepSeek', vendor: 'deepseek', state: 'ok', error_key: null, fetched_at: minutesAgoIso(5), basis: 'balance', limits: [], expires_at: null, expiry_known: false, today_spend: 0, month_spend: 0, currency: 'CNY' },
      ],
    },
  ],
};

const BALANCE_ALL_FORMS: BalanceSummary = {
  refresh_interval_seconds: 300,
  unsupported: [],
  pending: [],
  accounts: [
    BALANCE_GOOD.accounts[0],
    {
      id: 'bal_relay_limit',
      kind: 'relay',
      host: 'relay-b.example.net',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: minutesAgoIso(5),
      balances: [],
      sources: [
        {
          source_id: 'src_lim',
          display_name: 'Relay Key',
          vendor: 'openai',
          state: 'ok',
          error_key: null,
          fetched_at: minutesAgoIso(5),
          basis: 'key_limit',
          limits: [{ period: '1d', limit: 50, used: 19, remaining: 31, used_pct: 38, resets_at: localIso(1, 0, 0) }],
          expires_at: null,
          expiry_known: false,
          today_spend: 19,
          month_spend: 120,
          currency: 'USD',
        },
      ],
    },
    {
      id: 'bal_deepseek',
      kind: 'direct',
      host: 'api.deepseek.com',
      display_name: 'DeepSeek',
      state: 'ok',
      error_key: null,
      fetched_at: minutesAgoIso(5),
      balances: [
        { currency: 'CNY', amount: 86.4, topped_up: 80, granted: 6.4, daily_fall: 38.4, days_left: 2.2, state: 'ok', fetched_at: minutesAgoIso(5), source_ids: ['src_ds'] },
      ],
      sources: [
        { source_id: 'src_ds', display_name: 'DeepSeek', vendor: 'deepseek', state: 'ok', error_key: null, fetched_at: minutesAgoIso(5), basis: 'balance', limits: [], expires_at: null, expiry_known: false, today_spend: 38.4, month_spend: 200, currency: 'CNY' },
      ],
    },
    {
      id: 'bal_moonshot',
      kind: 'direct',
      host: 'api.moonshot.cn',
      display_name: 'Moonshot',
      state: 'stale',
      error_key: null,
      fetched_at: minutesAgoIso(180),
      balances: [
        { currency: 'CNY', amount: 212.0, topped_up: null, granted: null, daily_fall: null, days_left: null, state: 'stale', fetched_at: minutesAgoIso(180), source_ids: ['src_ms'] },
      ],
      sources: [
        { source_id: 'src_ms', display_name: 'Moonshot', vendor: 'kimi', state: 'stale', error_key: null, fetched_at: minutesAgoIso(180), basis: 'balance', limits: [], expires_at: null, expiry_known: false, today_spend: 0, month_spend: 0, currency: 'CNY' },
      ],
    },
    BALANCE_LOW.accounts[1],
  ],
};

const sceneDefaults = {
  bots: team,
  statuses: HEALTHY_STATUSES,
  sources: HEALTHY_SOURCES,
  quota: QUOTA_GOOD,
  balance: BALANCE_GOOD,
  modelLabels: MODEL_LABELS,
  now: NOW,
};

const csoBot = team[1];
const csoAgent: VibeAgentFull = {
  ...agentBrief(csoBot.handle, 'vibey', {
    model: OPUS,
    reasoning_effort: 'xhigh',
    description: csoBot.role || null,
    source: 'user',
    bot: { handle: csoBot.handle, display_name: csoBot.display_name, builtin: false },
  }),
  system_prompt: '负责依赖与权限的安全审计。每周一汇报一次：先列高危，再列建议。',
  metadata: {},
  created_at: new Date(NOW - 86_400_000).toISOString(),
};

const efforts = (...values: string[]) => values.map((value) => ({ value, label: value }));
const detailFixtures = workbenchFixtures(
  {
    '/api/models/agents/vibey/models': {
      ok: true,
      agent: {
        backend: 'vibey',
        mode: 'hub',
        catalog_models: [
          {
            id: OPUS,
            display_name: MODEL_LABELS[OPUS],
            routeable: true,
            reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
          },
          {
            id: NEON,
            display_name: MODEL_LABELS[NEON],
            routeable: true,
            reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
          },
        ],
      },
    },
    '/api/vibey/models': {
      ok: true,
      models: [OPUS, NEON],
      model_labels: MODEL_LABELS,
      reasoning_options: {
        [OPUS]: efforts('low', 'medium', 'high', 'xhigh'),
        [NEON]: efforts('low', 'medium', 'high', 'xhigh'),
      },
    },
  },
  { bots: team },
);

const fixtures = workbenchFixtures();

const designFrames = frames([
  {
    name: 'good-day',
    title: '智能 · 好的一天（手机）',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} />,
  },
  {
    name: 'desktop',
    title: '智能 · 好的一天（桌面）',
    width: 1192,
    height: 760,
    status: 'shipped',
    fixtures,
    render: consolePage(<IntelligenceScene {...sceneDefaults} wide />),
  },
  {
    name: 'desktop-selected',
    title: '智能 · 桌面选中伙伴',
    width: 1192,
    height: 860,
    status: 'shipped',
    fixtures: detailFixtures,
    render: consolePage(
      <IntelligenceScene {...sceneDefaults} wide selectedHandle="cso" selectedAgent={csoAgent} />,
    ),
  },
  {
    name: 'empty-quota',
    title: '智能 · 一个订阅用完了',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} quota={QUOTA_EMPTY_GEMINI} />,
  },
  {
    name: 'stopped',
    title: '智能 · 有伙伴没有模型可用',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => (
      <IntelligenceScene
        {...sceneDefaults}
        statuses={STOPPED_STATUSES}
        sources={FAILING_SOURCES}
        quota={QUOTA_REAUTH_GEMINI}
      />
    ),
  },
  {
    name: 'no-model',
    title: '智能 · 一位伙伴还没有选模型',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} statuses={NO_MODEL_STATUSES} />,
  },
  {
    name: 'gateway-off',
    title: '智能 · 模型网关未开启',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} statuses={GATEWAY_OFF_STATUSES} />,
  },
  {
    name: 'low-balance',
    title: '智能 · 余额不足 3 天与负数',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} balance={BALANCE_LOW} />,
  },
  {
    name: 'first-use',
    title: '智能 · 第一次用',
    width: 390,
    height: 520,
    status: 'shipped',
    fixtures,
    render: () => (
      <IntelligenceScene
        {...sceneDefaults}
        bots={[mainBot]}
        statuses={[{ handle: 'main', model: null, reasoning_effort: null, state: 'none', retry_at: null, reason: 'no_source', action_source: null, current_source: null, usual: null }]}
        sources={[]}
        quota={null}
        balance={null}
        running={0}
        templates={5}
      />
    ),
  },
  {
    name: 'viewer',
    title: '智能 · 查看者看到的',
    width: 390,
    height: 460,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} role="viewer" />,
  },
  {
    name: 'member',
    title: '智能 · 管理者看到的',
    width: 390,
    height: 1120,
    status: 'shipped',
    fixtures,
    render: () => <IntelligenceScene {...sceneDefaults} role="member" />,
  },
  {
    name: 'quota-forms',
    title: '额度 · 订阅的一行，各种样子',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures,
    render: () => (
      <div className="min-h-full bg-background px-4 py-3">
        <QuotaRowsGroup rows={deriveQuotaRows(QUOTA_ALL_FORMS, NOW)} now={NOW} />
      </div>
    ),
  },
  {
    name: 'balance-forms',
    title: '余额 · 一行，各种样子',
    width: 390,
    height: 520,
    status: 'shipped',
    fixtures,
    render: () => (
      <div className="min-h-full bg-background px-4 py-3">
        <BalanceRowsGroup rows={deriveBalanceRows(BALANCE_ALL_FORMS, NOW)} now={NOW} />
      </div>
    ),
  },
  {
    name: 'gateway-forms',
    title: '模型网关 · 四种说法',
    width: 390,
    height: 260,
    status: 'shipped',
    fixtures,
    render: () => (
      <div className="min-h-full bg-background px-4 py-3">
        <GatewayDoorsGroup
          gateways={[
            { kind: 'ok', models: 17, sources: 9 },
            { kind: 'failing', failing: 1, models: 17, sources: 9 },
            { kind: 'empty' },
            { kind: 'unread' },
          ]}
        />
      </div>
    ),
  },
]);

export default designFrames;
