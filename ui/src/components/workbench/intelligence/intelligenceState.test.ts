import { describe, expect, it } from 'vitest';

import i18n from '@/i18n';
import type {
  BalanceAccount,
  BalanceSummary,
  QuotaSummary,
  QuotaWindow,
  Source,
} from '@/components/settings/models/types';
import type { ModelBotStatus, VibeAgentBrief } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';

import {
  deriveBalanceRows,
  deriveGatewaySummary,
  deriveIntelligenceSubtitle,
  derivePartnerRows,
  deriveQuotaRows,
  describeResetClock,
  pickTightestBalanceLimit,
  pickTightestQuotaWindow,
} from './intelligenceState';
import {
  formatBalancePeriod,
  formatGatewayStateText,
  formatPartnerModelLine,
  formatPartnerStoppedLine,
  formatSubtitleText,
} from './intelligenceCopy';

// Fixed local instant: Thu Dec 24 2026 18:00 local time.
const NOW = new Date(2026, 11, 24, 18, 0, 0).getTime();
const localIso = (dayOffset: number, hour: number, minute: number) =>
  new Date(2026, 11, 24 + dayOffset, hour, minute, 0).toISOString();

const makeBot = (handle: string, name: string, builtin = false, agentName: string = handle): Bot => ({
  handle,
  display_name: name,
  avatar: builtin ? { kind: 'mascot' } : null,
  role: '',
  agent_name: agentName,
  session_id: `ses_${handle}`,
  builtin,
  hide_details: true,
});

const TEAM: Bot[] = [
  makeBot('main', '歪比', true),
  makeBot('pm', '产品经理'),
  makeBot('cso', '首席安全官'),
  makeBot('research', '研究员'),
];

const makeStatus = (
  handle: string,
  overrides: Partial<ModelBotStatus> = {},
): ModelBotStatus => ({
  handle,
  model: 'claude-opus-5-6',
  reasoning_effort: 'high',
  state: 'ok',
  retry_at: null,
  reason: null,
  action_source: null,
  current_source: { id: 'src_relay_a', display_name: 'Relay A' },
  usual: true,
  ...overrides,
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
    models: [{ id: 'claude-opus-5-6', display_name: 'Claude Opus 5.6', origin: 'discovered' }],
    ...overrides,
  }) as Source;

const tZh = i18n.getFixedT('zh');
const tEn = i18n.getFixedT('en');

describe('intelligenceState — subtitle priority and scene copy', () => {
  it('states every partner has a model on a good day (single and multiple)', () => {
    const statuses = TEAM.map((b) => makeStatus(b.handle));
    const partners = derivePartnerRows({
      bots: TEAM,
      botStatuses: statuses,
      agents: [],
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const sub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: statuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 9,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', sub)).toBe('4 位伙伴都有模型可用。');
    expect(formatSubtitleText(tEn, 'en', sub)).toBe('All 4 Bots have a model.');

    const singleSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: [partners[0]],
      botStatuses: [statuses[0]],
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 1,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', singleSub)).toBe('歪比有模型可用。');
    expect(formatSubtitleText(tEn, 'en', singleSub)).toBe('歪比 has a model.');
  });

  it('never claims all well when /api/models/bots is unread or missing a partner', () => {
    const partialStatuses = TEAM.slice(0, 3).map((b) => makeStatus(b.handle));
    const partners = derivePartnerRows({
      bots: TEAM,
      botStatuses: partialStatuses,
      agents: [],
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const missingOne = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: partialStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 3,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', missingOne)).toBe('暂时读不到模型状态。');

    const unread = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: TEAM.map((b) => makeStatus(b.handle)),
      botStatusesReady: false,
      sourcesReady: true,
      sourcesCount: 3,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', unread)).toBe('暂时读不到模型状态。');
  });

  it('shows first-use no-source sentence only when sources were read and are empty', () => {
    const mainOnly = [TEAM[0]];
    const partners = derivePartnerRows({
      bots: mainOnly,
      botStatuses: [
        makeStatus('main', { state: 'none', reason: 'no_source', model: null, reasoning_effort: null }),
      ],
      agents: [],
      sources: [],
      sourcesReady: true,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(partners[0].stopped).toBeNull();
    expect(formatPartnerModelLine(tZh, partners[0])).toBe('还没有模型');

    const firstUse = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: null,
      botStatusesReady: false,
      sourcesReady: true,
      sourcesCount: 0,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', firstUse)).toBe('还没有模型来源，歪比现在不能回答。');

    const unreadSources = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: null,
      botStatusesReady: false,
      sourcesReady: false,
      sourcesCount: 0,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', unreadSources)).toBe('暂时读不到模型状态。');
  });

  it('calls a source 中转站 only when balanceSummary marks it kind=relay; otherwise names the source', () => {
    const deepseekSource = makeSource('src_deepseek', {
      vendor: 'deepseek',
      display_name: 'DeepSeek',
      base_url: 'https://api.deepseek.com/v1',
    });
    const relaySource = makeSource('src_relay', {
      vendor: 'openai',
      display_name: 'Relay A',
      base_url: 'https://relay.example.com/v1',
    });
    const balanceSummary: BalanceSummary = {
      refresh_interval_seconds: 300,
      unsupported: [],
      pending: [],
      accounts: [
        {
          id: 'bal_relay',
          kind: 'relay',
          host: 'relay.example.com',
          display_name: null,
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          balances: [],
          sources: [
            {
              source_id: 'src_relay',
              display_name: 'Relay A',
              vendor: 'openai',
              state: 'ok',
              error_key: null,
              fetched_at: localIso(0, 17, 55),
              basis: 'balance',
              limits: [],
              expires_at: null,
              expiry_known: false,
              currency: 'USD',
              today_spend: 0,
              month_spend: 0,
            },
          ],
        },
        {
          id: 'bal_ds',
          kind: 'direct',
          host: 'api.deepseek.com',
          display_name: 'DeepSeek',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          balances: [],
          sources: [
            {
              source_id: 'src_deepseek',
              display_name: 'DeepSeek',
              vendor: 'deepseek',
              state: 'ok',
              error_key: null,
              fetched_at: localIso(0, 17, 55),
              basis: 'balance',
              limits: [],
              expires_at: null,
              expiry_known: false,
              currency: 'CNY',
              today_spend: 0,
              month_spend: 0,
            },
          ],
        },
      ],
    };

    const statuses = [
      makeStatus('main', {
        state: 'interrupted',
        reason: 'balance_exhausted',
        action_source: { id: 'src_deepseek', display_name: 'DeepSeek' },
      }),
      makeStatus('pm', {
        state: 'interrupted',
        reason: 'balance_exhausted',
        action_source: { id: 'src_relay', display_name: 'Relay A' },
      }),
    ];
    const partners = derivePartnerRows({
      bots: TEAM.slice(0, 2),
      botStatuses: statuses,
      agents: [],
      sources: [deepseekSource, relaySource],
      balanceSummary,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    // Direct DeepSeek must NOT be called 中转站 even with official base_url.
    expect(formatPartnerStoppedLine(tZh, 'zh', partners[0].stopped!)).toBe(
      '现在没有模型可用 · DeepSeek 余额用完了',
    );
    // Relay classified in balanceSummary IS called 中转站.
    expect(formatPartnerStoppedLine(tZh, 'zh', partners[1].stopped!)).toBe(
      '现在没有模型可用 · 中转站余额用完了',
    );
  });

  it('reports stopped partners, gateway_off cause, tomorrow wording without "at", and drops passed clocks', () => {
    const sources = [
      makeSource('src_gemini', { vendor: 'gemini', display_name: 'Gemini', kind: 'subscription' }),
    ];

    // Same cause (`credential_expired` on Gemini).
    const sameCauseStatuses = [
      makeStatus('main'),
      makeStatus('pm'),
      makeStatus('cso', {
        state: 'interrupted',
        reason: 'credential_expired',
        action_source: { id: 'src_gemini', display_name: 'Gemini' },
      }),
      makeStatus('research', {
        state: 'interrupted',
        reason: 'credential_expired',
        action_source: { id: 'src_gemini', display_name: 'Gemini' },
      }),
    ];
    const sameCausePartners = derivePartnerRows({
      bots: TEAM,
      botStatuses: sameCauseStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const sameCauseSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: sameCausePartners,
      botStatuses: sameCauseStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', sameCauseSub)).toBe(
      '首席安全官、研究员现在没有模型可用：Gemini 要重新登录。',
    );
    expect(formatPartnerStoppedLine(tEn, 'en', sameCausePartners[2].stopped!)).toBe(
      'No model now · Gemini needs sign-in',
    );

    // `gateway_off` (user's own switch) renders 「模型网关未开启」.
    const gatewayOffStatuses = [
      makeStatus('main', { state: 'interrupted', reason: 'gateway_off' }),
    ];
    const gatewayOffPartners = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: gatewayOffStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(formatPartnerStoppedLine(tZh, 'zh', gatewayOffPartners[0].stopped!)).toBe(
      '现在没有模型可用 · 模型网关未开启',
    );

    // Waiting with tomorrow recovery time: EN uses "back tomorrow 01:11" (never "back at Tomorrow 01:11").
    const tomorrowStatuses = [
      makeStatus('main', {
        state: 'waiting',
        retry_at: localIso(1, 1, 11),
        reason: 'credential_expired',
      }),
    ];
    const tomorrowPartners = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: tomorrowStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const tomorrowSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: tomorrowPartners,
      botStatuses: tomorrowStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 1,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tEn, 'en', tomorrowSub)).toBe(
      '歪比 has no model available now, back tomorrow 01:11.',
    );
    expect(formatPartnerStoppedLine(tEn, 'en', tomorrowPartners[0].stopped!)).toBe(
      'No model now · back tomorrow 01:11',
    );

    // Passed recovery timestamp (`<= now`): describeResetClock returns null so expired hour disappears.
    expect(describeResetClock(localIso(0, 17, 59), NOW)).toBeNull();
    expect(describeResetClock(localIso(0, 18, 0), NOW)).toBeNull();
    const pastWaitPartners = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: [makeStatus('main', { state: 'waiting', retry_at: localIso(0, 17, 55) })],
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(formatPartnerStoppedLine(tZh, 'zh', pastWaitPartners[0].stopped!)).toBe('现在没有模型可用');

    // Different causes across two stopped partners -> names of all, no cause in subtitle.
    const diffStatuses = [
      makeStatus('main'),
      makeStatus('pm'),
      makeStatus('cso', {
        state: 'interrupted',
        reason: 'credential_expired',
        action_source: { id: 'src_gemini', display_name: 'Gemini' },
      }),
      makeStatus('research', {
        state: 'interrupted',
        reason: 'gateway_off',
      }),
    ];
    const diffPartners = derivePartnerRows({
      bots: TEAM,
      botStatuses: diffStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const diffSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: diffPartners,
      botStatuses: diffStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', diffSub)).toBe('首席安全官、研究员现在没有模型可用。');
  });

  it('handles one partner with no_model (subtitle after stopped) and no_source with non-empty sources', () => {
    const sources = [makeSource('src_search', { protocol: 'search' as Source['protocol'], models: [] })];

    // One partner with `state: 'none', reason: 'no_model'`, others fine.
    const noModelStatuses = [
      makeStatus('main'),
      makeStatus('pm', { state: 'none', reason: 'no_model', model: null, reasoning_effort: null }),
    ];
    const noModelPartners = derivePartnerRows({
      bots: TEAM.slice(0, 2),
      botStatuses: noModelStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const noModelSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: noModelPartners,
      botStatuses: noModelStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 1,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', noModelSub)).toBe('产品经理还没有选模型。');
    expect(formatSubtitleText(tEn, 'en', noModelSub)).toBe('产品经理 has no model yet.');

    // `no_source` with a non-empty source list: row says 「现在没有模型可用」, NOT 「还没有模型」.
    const noSourceStatuses = [
      makeStatus('main', { state: 'none', reason: 'no_source', model: 'claude-opus-5-6' }),
    ];
    const noSourcePartners = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: noSourceStatuses,
      agents: [],
      sources,
      sourcesReady: true,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(noSourcePartners[0].stopped).toEqual({ kind: 'interrupted', cause: null });
    expect(formatPartnerStoppedLine(tZh, 'zh', noSourcePartners[0].stopped!)).toBe('现在没有模型可用');
  });

  it('names the specific account in used-up quota subtitle when a vendor has two accounts', () => {
    const statuses = TEAM.map((b) => makeStatus(b.handle));
    const partners = derivePartnerRows({
      bots: TEAM,
      botStatuses: statuses,
      agents: [],
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const twoAnthropic: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        {
          source_id: 'q_anth_1',
          vendor: 'anthropic',
          display_name: 'Personal',
          account_label: 'a@example.com',
          plan: 'max',
          fetched_at: localIso(0, 17, 55),
          state: 'ok',
          windows: [
            { id: 'w5h', kind: 'session', label: '5h', used_pct: 100, window_seconds: 18000, resets_at: localIso(0, 19, 5) },
          ],
        },
        {
          source_id: 'q_anth_2',
          vendor: 'anthropic',
          display_name: 'Work',
          account_label: 'b@example.com',
          plan: 'team',
          fetched_at: localIso(0, 17, 55),
          state: 'ok',
          windows: [
            { id: 'w5h', kind: 'session', label: '5h', used_pct: 10, window_seconds: 18000, resets_at: localIso(0, 21, 0) },
          ],
        },
      ],
    };
    const sub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: statuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: deriveQuotaRows(twoAnthropic, NOW),
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', sub)).toBe(
      '4 位伙伴都有模型可用。Anthropic（Personal） 订阅已用完，19:05 恢复。',
    );
    expect(formatSubtitleText(tEn, 'en', sub)).toBe(
      'All 4 Bots have a model. The Anthropic (Personal) subscription is used up, back at 19:05.',
    );
  });

  it('reports fresh low balance as 4th priority, ignores stale/error balances, and never marks a partner stopped from balance=0', () => {
    const statuses = TEAM.map((b) =>
      makeStatus(b.handle, { current_source: { id: 'src_relay_1', display_name: 'Relay A' } }),
    );
    const partners = derivePartnerRows({
      bots: TEAM,
      botStatuses: statuses,
      agents: [],
      sources: [makeSource('src_relay_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });

    // Error account skipped; stale balance skipped; only fresh balance triggers urgent subtitle.
    const balanceWithErrorAndStale: BalanceSummary = {
      refresh_interval_seconds: 300,
      unsupported: [],
      pending: [],
      accounts: [
        {
          id: 'bal_err',
          kind: 'relay',
          host: 'broken.example.com',
          display_name: null,
          state: 'error',
          error_key: 'models.balance.error.unavailable',
          fetched_at: null,
          balances: [
            { currency: 'USD', amount: 1, topped_up: null, granted: null, daily_fall: 5, days_left: 0.2, state: 'ok', fetched_at: localIso(0, 17, 55), source_ids: ['src_relay_1'] },
          ],
          sources: [],
        },
        {
          id: 'bal_stale',
          kind: 'relay',
          host: 'stale.example.com',
          display_name: null,
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          balances: [
            { currency: 'USD', amount: 2, topped_up: null, granted: null, daily_fall: 4, days_left: 0.5, state: 'stale', fetched_at: localIso(0, 14, 0), source_ids: ['src_relay_1'] },
          ],
          sources: [],
        },
      ],
    };
    const noWarnSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: statuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: balanceWithErrorAndStale,
    });
    expect(formatSubtitleText(tZh, 'zh', noWarnSub)).toBe('4 位伙伴都有模型可用。');

    // Fresh balance < 1 day triggers today warning without stopping partners.
    const freshTodayBalance: BalanceSummary = {
      refresh_interval_seconds: 300,
      unsupported: [],
      pending: [],
      accounts: [
        {
          id: 'bal_relay',
          kind: 'relay',
          host: 'relay.example.com',
          display_name: null,
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          balances: [
            { currency: 'USD', amount: 0, topped_up: null, granted: null, daily_fall: 10, days_left: 0.2, state: 'ok', fetched_at: localIso(0, 17, 55), source_ids: ['src_relay_1'] },
          ],
          sources: [],
        },
      ],
    };
    expect(partners.every((p) => p.stopped === null)).toBe(true);
    const todaySub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: statuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: freshTodayBalance,
    });
    expect(formatSubtitleText(tZh, 'zh', todaySub)).toBe(
      '4 位伙伴都有模型可用。中转站余额今天就会用完。',
    );
  });

  it('produces viewer subtitle with count, empty, and unread (botsListed=false) states', () => {
    const partners = derivePartnerRows({
      bots: TEAM,
      botStatuses: null,
      agents: [],
      sources: null,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(
      formatSubtitleText(
        tZh,
        'zh',
        deriveIntelligenceSubtitle({
          canReadModels: false,
          botsListed: true,
          partners,
          botStatuses: null,
          botStatusesReady: false,
          sourcesReady: false,
          sourcesCount: 0,
          quotaRows: [],
          balanceSummary: null,
        }),
      ),
    ).toBe('4 位伙伴。');
    expect(
      formatSubtitleText(
        tZh,
        'zh',
        deriveIntelligenceSubtitle({
          canReadModels: false,
          botsListed: true,
          partners: [],
          botStatuses: null,
          botStatusesReady: false,
          sourcesReady: false,
          sourcesCount: 0,
          quotaRows: [],
          balanceSummary: null,
        }),
      ),
    ).toBe('还没有可以对话的伙伴。');
    // First /api/bots read failed (`botsListed: false`): never claims "no Bots".
    expect(
      formatSubtitleText(
        tZh,
        'zh',
        deriveIntelligenceSubtitle({
          canReadModels: false,
          botsListed: false,
          partners: [],
          botStatuses: null,
          botStatusesReady: false,
          sourcesReady: false,
          sourcesCount: 0,
          quotaRows: [],
          balanceSummary: null,
        }),
      ),
    ).toBe('暂时读不到伙伴列表。');
  });
});

describe('intelligenceState — partner unknown fallback, quota ordering, balance, and gateway', () => {
  it('omits model line when both /api/models/bots and matching agent are unknown (e.g. member roster)', () => {
    const memberBot = makeBot('cso', '首席安全官', false, '');
    const rows = derivePartnerRows({
      bots: [memberBot],
      botStatuses: null,
      agents: [],
      sources: null,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(rows[0].modelKnown).toBe(false);
    expect(formatPartnerModelLine(tZh, rows[0])).toBeNull();

    // With a matching VibeAgentBrief, fallback works and modelKnown is true.
    const agents: VibeAgentBrief[] = [
      {
        id: 'a1',
        name: 'main',
        backend: 'vibey',
        enabled: true,
        source: 'builtin',
        model: 'claude-opus-5-6',
        reasoning_effort: 'xhigh',
        description: null,
        updated_at: localIso(0, 12, 0),
        bot: { handle: 'main', display_name: '歪比', builtin: true },
      },
    ];
    const fallbackRows = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: null,
      agents,
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(fallbackRows[0].modelKnown).toBe(true);
    expect(formatPartnerModelLine(tZh, fallbackRows[0])).toBe('Claude Opus 5.6 · 极高');
  });

  it('sorts reauth FIRST under 额度, then exhausted, then ascending %, and marks retained rows stale on later read failure', () => {
    const windows: QuotaWindow[] = [
      { id: 'w_week', kind: 'weekly', label: 'weekly', used_pct: 52, window_seconds: 604800, resets_at: localIso(2, 22, 0) },
      { id: 'w_5h', kind: 'session', label: '5h', used_pct: 12, window_seconds: 18000, resets_at: localIso(0, 21, 0) },
    ];
    expect(pickTightestQuotaWindow(windows, NOW)?.id).toBe('w_week');

    const summary: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        {
          source_id: 's_oai',
          vendor: 'openai',
          display_name: 'OpenAI',
          account_label: null,
          plan: 'chatgpt_pro',
          fetched_at: localIso(0, 17, 50),
          state: 'ok',
          windows: [{ id: 'w1', kind: 'weekly', label: 'weekly', used_pct: 6, window_seconds: 604800, resets_at: localIso(3, 22, 16) }],
        },
        {
          source_id: 's_gem_empty',
          vendor: 'gemini',
          display_name: 'Gemini',
          account_label: null,
          plan: null,
          fetched_at: localIso(0, 17, 55),
          state: 'ok',
          windows: [{ id: 'w3', kind: 'session', label: '5h', used_pct: 100, window_seconds: 18000, resets_at: localIso(0, 19, 5) }],
        },
        {
          source_id: 's_anth_reauth',
          vendor: 'anthropic',
          display_name: 'Anthropic',
          account_label: null,
          plan: 'team',
          fetched_at: localIso(0, 15, 0),
          state: 'auth_expired',
          windows: [{ id: 'w2', kind: 'weekly', label: 'weekly', used_pct: 40, window_seconds: 604800, resets_at: localIso(2, 22, 0) }],
        },
      ],
    };

    const rows = deriveQuotaRows(summary, NOW);
    // Reauth FIRST, then exhausted, then ascending remaining %.
    expect(rows.map((r) => r.id)).toEqual(['s_anth_reauth', 's_gem_empty', 's_oai']);

    // When a later quota read fails, previously-ok rows degrade to `stale` with fetchedAtMs.
    const failedRows = deriveQuotaRows(summary, NOW, NOW - 120_000);
    expect(failedRows.find((r) => r.id === 's_oai')?.state).toBe('stale');
    expect(failedRows.find((r) => r.id === 's_oai')?.fetchedAtMs).toBe(Date.parse(localIso(0, 17, 50)));
  });

  it('uses modelHubBalancePath, takes fresh amounts when any exist, and prefers ok limit keys over stale ones', () => {
    const staleEntryIso = localIso(-3, 14, 0);
    const newerAccountIso = localIso(0, 17, 50);
    const staleBalanceRelay: BalanceAccount = {
      id: 'bal_stale_entry',
      kind: 'relay',
      host: 'relay.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: newerAccountIso,
      balances: [
        {
          currency: 'USD',
          amount: 20,
          topped_up: null,
          granted: null,
          daily_fall: 10,
          days_left: 2,
          state: 'stale',
          fetched_at: staleEntryIso,
          source_ids: ['s1'],
        },
      ],
      sources: [],
    };
    const shareOnlyPlan: BalanceAccount = {
      id: 'bal_zhipu',
      kind: 'direct',
      host: 'open.bigmodel.cn',
      display_name: 'Zhipu AI',
      state: 'ok',
      error_key: null,
      fetched_at: newerAccountIso,
      balances: [],
      sources: [
        {
          source_id: 'src_zhipu',
          display_name: 'Zhipu AI',
          vendor: 'zhipuai',
          state: 'ok',
          error_key: null,
          fetched_at: newerAccountIso,
          basis: 'plan',
          limits: [
            { period: '30d', limit: 100, used: 0, remaining: null, used_pct: null, resets_at: null },
            { period: '5h', limit: null, used: null, remaining: null, used_pct: 35, resets_at: localIso(0, 21, 0) },
          ],
          expires_at: null,
          expiry_known: false,
          today_spend: null,
          month_spend: null,
          currency: null,
        },
      ],
    };

    expect(pickTightestBalanceLimit(shareOnlyPlan.sources, NOW)?.leftPct).toBe(65);
    const rows = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [staleBalanceRelay, shareOnlyPlan], unsupported: [], pending: [] },
      NOW,
    );
    const staleRow = rows.find((r) => r.id === 'bal_stale_entry')!;
    expect(staleRow.staleFetchedAtMs).toBe(Date.parse(staleEntryIso));
    expect(staleRow.lastsDays).toBeNull();
    expect(staleRow.to).toBe('/balance/bal_stale_entry');

    const planRow = rows.find((r) => r.id === 'bal_zhipu')!;
    expect(planRow.amounts).toEqual([]);
    expect(planRow.limit?.leftPct).toBe(65);
    expect(planRow.to).toBe('/balance/bal_zhipu');

    // Fresh $10 alongside a 3-day-old stale $42: take amounts ONLY from `fresh`,
    // so the old $42 does not stand beside $10 without its age.
    const partialRelay: BalanceAccount = {
      id: 'bal_partial',
      kind: 'relay',
      host: 'partial.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: newerAccountIso,
      balances: [
        {
          currency: 'USD',
          amount: 10,
          topped_up: null,
          granted: null,
          daily_fall: 2,
          days_left: 5,
          state: 'ok',
          fetched_at: newerAccountIso,
          source_ids: ['s_fresh'],
        },
        {
          currency: 'USD',
          amount: 42,
          topped_up: null,
          granted: null,
          daily_fall: 10,
          days_left: 4,
          state: 'stale',
          fetched_at: staleEntryIso,
          source_ids: ['s_stale'],
        },
      ],
      sources: [],
    };
    const [partialRow] = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [partialRelay], unsupported: [], pending: [] },
      NOW,
    );
    expect(partialRow.amounts).toEqual([{ currency: 'USD', amount: 10, empty: false }]);
    expect(partialRow.staleFetchedAtMs).toBeNull();
    expect(partialRow.lastsDays).toBe(5);

    // `pickTightestBalanceLimit`: a stale key with tighter used_pct is ignored when an `ok` key exists.
    const mixedLimitAccount: BalanceAccount = {
      id: 'bal_mixed_limits',
      kind: 'relay',
      host: 'limits.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: newerAccountIso,
      balances: [],
      sources: [
        {
          source_id: 's_stale_lim',
          display_name: 'Stale key',
          vendor: 'openai',
          state: 'stale',
          error_key: null,
          fetched_at: staleEntryIso,
          basis: 'key_limit',
          limits: [{ period: '5h', limit: 100, used: 95, remaining: 5, used_pct: 95, resets_at: localIso(0, 20, 0) }],
          expires_at: null,
          expiry_known: false,
          today_spend: null,
          month_spend: null,
          currency: 'USD',
        },
        {
          source_id: 's_fresh_lim',
          display_name: 'Fresh key',
          vendor: 'openai',
          state: 'ok',
          error_key: null,
          fetched_at: newerAccountIso,
          basis: 'key_limit',
          limits: [{ period: '1d', limit: 100, used: 30, remaining: 70, used_pct: 30, resets_at: localIso(1, 0, 0) }],
          expires_at: null,
          expiry_known: false,
          today_spend: 30,
          month_spend: 90,
          currency: 'USD',
        },
      ],
    };
    const [mixedLimitRow] = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [mixedLimitAccount], unsupported: [], pending: [] },
      NOW,
    );
    expect(mixedLimitRow.limit?.period).toBe('1d');
    expect(mixedLimitRow.limit?.leftPct).toBe(70);
    expect(mixedLimitRow.staleFetchedAtMs).toBeNull();
  });

  it('produces all four gateway sentences with proper EN singular/plural agreement', () => {
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(null))).toBe('暂时读不到');
    expect(formatGatewayStateText(tZh, deriveGatewaySummary([]))).toBe('还没有来源');

    const oneModelOneSource = [makeSource('s1', { state: { status: 'active' } })];
    expect(formatGatewayStateText(tEn, deriveGatewaySummary(oneModelOneSource))).toBe(
      '1 model · 1 source OK',
    );
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(oneModelOneSource))).toBe(
      '1 个模型 · 1 个来源，都正常',
    );

    const twoWithCooldown = [
      makeSource('s1', { state: { status: 'active' } }),
      makeSource('s2', {
        state: { status: 'cooldown' },
        models: [{ id: 'gemini-4-neon', display_name: 'Gemini 4 Neon', origin: 'discovered' }],
      }),
    ];
    expect(formatGatewayStateText(tEn, deriveGatewaySummary(twoWithCooldown))).toBe(
      '2 models · 2 sources OK',
    );
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(twoWithCooldown))).toBe(
      '2 个模型 · 2 个来源，都正常',
    );

    const failing = [...twoWithCooldown, makeSource('s3', { state: { status: 'needs_action' } })];
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(failing))).toBe('1 个来源出错');
  });

  it('keeps exhausted limits and quota windows with unknown reset ahead of timed ones (Infinity tie-break)', () => {
    // Finding #1 (balance): timed 5h exhausted + non-resetting total exhausted -> total wins in BOTH orders.
    const timedFirst = pickTightestBalanceLimit(
      [
        {
          source_id: 's_cap',
          display_name: 'Capped',
          vendor: 'openai',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          basis: 'key_limit',
          limits: [
            { period: '5h', limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at: localIso(0, 19, 5) },
            { period: 'total', limit: 100, used: 100, remaining: 0, used_pct: 100, resets_at: null },
          ],
          expires_at: null,
          expiry_known: false,
          today_spend: 10,
          month_spend: 100,
          currency: 'USD',
        },
      ],
      NOW,
    );
    expect(timedFirst?.period).toBe('total');
    expect(timedFirst?.resets).toBeNull();

    const unknownFirst = pickTightestBalanceLimit(
      [
        {
          source_id: 's_cap',
          display_name: 'Capped',
          vendor: 'openai',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          basis: 'key_limit',
          limits: [
            { period: 'total', limit: 100, used: 100, remaining: 0, used_pct: 100, resets_at: null },
            { period: '5h', limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at: localIso(0, 19, 5) },
          ],
          expires_at: null,
          expiry_known: false,
          today_spend: 10,
          month_spend: 100,
          currency: 'USD',
        },
      ],
      NOW,
    );
    expect(unknownFirst?.period).toBe('total');
    expect(unknownFirst?.resets).toBeNull();

    // Finding #1 (subscription quota): timed 5h exhausted + unknown-reset weekly exhausted -> weekly wins in BOTH orders.
    const timedWindow: QuotaWindow = {
      id: 'w5h',
      kind: 'session',
      label: '5h',
      used_pct: 100,
      window_seconds: 18000,
      resets_at: localIso(0, 19, 5),
    };
    const unknownWindow: QuotaWindow = {
      id: 'w7d',
      kind: 'weekly',
      label: '7d',
      used_pct: 100,
      window_seconds: 604800,
      resets_at: null,
    };
    expect(pickTightestQuotaWindow([timedWindow, unknownWindow], NOW)?.id).toBe('w7d');
    expect(pickTightestQuotaWindow([unknownWindow, timedWindow], NOW)?.id).toBe('w7d');
  });

  it('marks zero balance as empty and sorts it ahead of positive low-days accounts', () => {
    const lowDaysAccount: BalanceAccount = {
      id: 'bal_low',
      kind: 'direct',
      host: 'api.low.example.com',
      display_name: 'Low',
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 55),
      balances: [
        {
          currency: 'USD',
          amount: 4,
          topped_up: null,
          granted: null,
          daily_fall: 2,
          days_left: 2,
          state: 'ok',
          fetched_at: localIso(0, 17, 55),
          source_ids: ['s_low'],
        },
      ],
      sources: [],
    };
    const zeroAccount: BalanceAccount = {
      id: 'bal_zero',
      kind: 'relay',
      host: 'zero.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 55),
      balances: [
        {
          currency: 'USD',
          amount: 0,
          topped_up: null,
          granted: null,
          daily_fall: null,
          days_left: null,
          state: 'ok',
          fetched_at: localIso(0, 17, 55),
          source_ids: ['s_zero'],
        },
      ],
      sources: [],
    };
    const rows = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [lowDaysAccount, zeroAccount], unsupported: [], pending: [] },
      NOW,
    );
    expect(rows.map((r) => r.id)).toEqual(['bal_zero', 'bal_low']);
    expect(rows[0].amounts).toEqual([{ currency: 'USD', amount: 0, empty: true }]);
    expect(rows[1].amounts).toEqual([{ currency: 'USD', amount: 4, empty: false }]);
  });

  it('names an account that was never read, says why without a figure, and puts it last', () => {
    const unread = (id: string, host: string, reasons: string[]): BalanceAccount => ({
      id, kind: 'relay', host, display_name: null, state: 'error', fetched_at: null, balances: [],
      error_key: `models.balance.error.${reasons[0]}`,
      sources: reasons.map((reason, index) => ({
        source_id: `${id}_${index}`, display_name: `Key ${index}`, vendor: 'openai', state: 'error' as const,
        error_key: `models.balance.error.${reason}`, fetched_at: null, basis: null, limits: [], expires_at: null,
        expiry_known: false, currency: null, today_spend: null, month_spend: null,
      })),
    });
    const read: BalanceAccount = {
      id: 'bal_read', kind: 'relay', host: 'b.example.com', display_name: null, state: 'ok', error_key: null,
      fetched_at: localIso(0, 17, 55), sources: [],
      balances: [{
        currency: 'USD', amount: 4, topped_up: null, granted: null, daily_fall: null, days_left: null,
        state: 'ok', fetched_at: localIso(0, 17, 55), source_ids: ['s'],
      }],
    };
    const rows = deriveBalanceRows({
      refresh_interval_seconds: 300, unsupported: [], pending: [],
      accounts: [
        unread('bal_slow', 'a.example.com', ['unavailable', 'unavailable']),
        unread('bal_one_refused', 'c.example.com', ['refused', 'unavailable']),
        unread('bal_refused', 'd.example.com', ['refused']),
        read,
      ],
    }, NOW);
    expect(rows.map((row) => [row.id, row.host, row.amounts.length, row.unreadKey])).toEqual([
      ['bal_read', 'b.example.com', 1, null],
      ['bal_slow', 'a.example.com', 0, 'models.balance.error.unavailable'],
      // Its other key was not refused, so the relay as a whole is only unread.
      ['bal_one_refused', 'c.example.com', 0, 'models.balance.error.unavailable'],
      ['bal_refused', 'd.example.com', 0, 'models.balance.error.refused'],
    ]);
  });

  it('hides days on a two-wallet relay and uses only the first balance days on a two-currency direct provider', () => {
    const twoWalletRelay: BalanceAccount = {
      id: 'bal_relay_two',
      kind: 'relay',
      host: 'multi.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 55),
      balances: [
        {
          currency: 'USD',
          amount: 40,
          topped_up: null,
          granted: null,
          daily_fall: 4,
          days_left: 10,
          state: 'ok',
          fetched_at: localIso(0, 17, 55),
          source_ids: ['s_r1'],
        },
        {
          currency: 'CNY',
          amount: 20,
          topped_up: null,
          granted: null,
          daily_fall: 10,
          days_left: 2,
          state: 'ok',
          fetched_at: localIso(0, 17, 55),
          source_ids: ['s_r2'],
        },
      ],
      sources: [],
    };
    const twoCurrencyDirect: BalanceAccount = {
      id: 'bal_direct_two',
      kind: 'direct',
      host: 'api.deepseek.com',
      display_name: 'DeepSeek',
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 55),
      balances: [
        {
          currency: 'CNY',
          amount: 120,
          topped_up: 120,
          granted: 0,
          daily_fall: 10,
          days_left: 12.7,
          state: 'ok',
          fetched_at: localIso(0, 17, 55),
          source_ids: ['s_ds'],
        },
        {
          currency: 'USD',
          amount: 2,
          topped_up: 2,
          granted: 0,
          daily_fall: 1,
          days_left: 2,
          state: 'ok',
          fetched_at: localIso(0, 17, 55),
          source_ids: ['s_ds'],
        },
      ],
      sources: [],
    };
    const rows = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [twoWalletRelay, twoCurrencyDirect], unsupported: [], pending: [] },
      NOW,
    );
    const relayRow = rows.find((r) => r.id === 'bal_relay_two')!;
    const directRow = rows.find((r) => r.id === 'bal_direct_two')!;
    expect(relayRow.lastsDays).toBeNull();
    expect(directRow.lastsDays).toBe(12);
  });

  it('flags reset-passed limits and quota windows as wasReset and formats total limit via Balance keys', () => {
    const pastResetLimit = pickTightestBalanceLimit(
      [
        {
          source_id: 's_reset',
          display_name: 'Reset key',
          vendor: 'zhipuai',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 16, 0),
          basis: 'plan',
          limits: [
            { period: '5h', limit: null, used: null, remaining: null, used_pct: 90, resets_at: localIso(0, 17, 30) },
          ],
          expires_at: null,
          expiry_known: false,
          today_spend: null,
          month_spend: null,
          currency: null,
        },
      ],
      NOW,
    );
    expect(pastResetLimit).toEqual({
      period: '5h',
      leftPct: 100,
      resets: null,
      wasReset: true,
    });

    const pastResetQuota: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        {
          source_id: 'q_reset',
          vendor: 'anthropic',
          display_name: 'Anthropic',
          plan: 'max',
          fetched_at: localIso(0, 16, 0),
          state: 'ok',
          windows: [
            { id: 'w5h', kind: 'session', label: '5h', used_pct: 85, window_seconds: 18000, resets_at: localIso(0, 17, 30) },
          ],
        },
      ],
    };
    const [quotaRow] = deriveQuotaRows(pastResetQuota, NOW);
    expect(quotaRow.wasReset).toBe(true);
    expect(quotaRow.resets).toBeNull();

    // Finding #5: period labels reuse Balance.tsx keys (`总限额` / `Total limit`).
    expect(formatBalancePeriod(tZh, 'total')).toBe('总限额');
    expect(formatBalancePeriod(tEn, 'total')).toBe('Total limit');
  });
});
