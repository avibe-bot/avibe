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
  formatCurrencyAmount,
  pickTightestBalanceLimit,
  pickTightestQuotaWindow,
} from './intelligenceState';
import { formatGatewayStateText, formatSubtitleText } from './intelligenceCopy';

// Fixed local instant: Thu Dec 24 2026 18:00 local time.
const NOW = new Date(2026, 11, 24, 18, 0, 0).getTime();
const localIso = (dayOffset: number, hour: number, minute: number) =>
  new Date(2026, 11, 24 + dayOffset, hour, minute, 0).toISOString();

const makeBot = (handle: string, name: string, builtin = false): Bot => ({
  handle,
  display_name: name,
  avatar: builtin ? { kind: 'mascot' } : null,
  role: '',
  agent_name: handle,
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
      botStatuses: [makeStatus('main', { state: 'none', model: null, reasoning_effort: null })],
      agents: [],
      sources: [],
      displayName: (b) => b.display_name,
      now: NOW,
    });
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

  it('reports stopped partners with shared cause, shared waiting time, or omits cause when causes differ', () => {
    const sources = [
      makeSource('src_gemini', { vendor: 'gemini', display_name: 'Gemini', kind: 'subscription' }),
      makeSource('src_relay', {
        vendor: 'openai',
        display_name: 'Relay A',
        base_url: 'https://relay.example.com/v1',
      }),
    ];

    // Two partners stopped for the SAME cause (`credential_expired` on Gemini).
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

    // Waiting with BOTH `retry_at` and `reason`: shows ONLY time (texts-1942 #7 & CONTRACT).
    const waitingStatuses = [
      makeStatus('main'),
      makeStatus('pm'),
      makeStatus('cso', {
        state: 'waiting',
        retry_at: localIso(0, 19, 5),
        reason: 'credential_expired',
        action_source: { id: 'src_gemini', display_name: 'Gemini' },
      }),
      makeStatus('research', {
        state: 'waiting',
        retry_at: localIso(0, 19, 5),
        reason: 'quota_exhausted',
      }),
    ];
    const waitingPartners = derivePartnerRows({
      bots: TEAM,
      botStatuses: waitingStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const waitingSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: waitingPartners,
      botStatuses: waitingStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', waitingSub)).toBe(
      '首席安全官、研究员现在没有模型可用，19:05 恢复。',
    );

    // Two partners stopped for DIFFERENT causes -> names of all, NO cause in subtitle.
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
        reason: 'balance_exhausted',
        action_source: { id: 'src_relay', display_name: 'Relay A' },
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
    // Each row still carries its own cause.
    expect(diffPartners[2].stopped).toEqual({
      kind: 'interrupted',
      cause: { kind: 'credential_expired', sourceName: 'Gemini' },
    });
    expect(diffPartners[3].stopped).toEqual({
      kind: 'interrupted',
      cause: { kind: 'balance_exhausted', sourceName: 'Relay A', isRelay: true },
    });

    // Unknown reason code -> scene's line without a cause.
    const unknownCodeStatuses = [
      makeStatus('main', { state: 'interrupted', reason: 'future_unseen_code' }),
    ];
    const unknownCodePartners = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: unknownCodeStatuses,
      agents: [],
      sources,
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const unknownCodeSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners: unknownCodePartners,
      botStatuses: unknownCodeStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 1,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', unknownCodeSub)).toBe('歪比现在没有模型可用。');
  });

  it('reports used-up subscriptions (1 and >=2, with and without reset time) as 2nd priority', () => {
    const statuses = TEAM.map((b) => makeStatus(b.handle));
    const partners = derivePartnerRows({
      bots: TEAM,
      botStatuses: statuses,
      agents: [],
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const oneEmpty: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        {
          source_id: 'q_gemini',
          vendor: 'gemini',
          display_name: 'Gemini',
          account_label: null,
          plan: null,
          fetched_at: localIso(0, 17, 55),
          state: 'ok',
          windows: [
            {
              id: 'w5h',
              kind: 'session',
              label: '5h',
              used_pct: 100,
              window_seconds: 18000,
              resets_at: localIso(0, 19, 5),
            },
          ],
        },
      ],
    };
    const subOne = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: statuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 9,
      quotaRows: deriveQuotaRows(oneEmpty, NOW),
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', subOne)).toBe(
      '4 位伙伴都有模型可用。Gemini 订阅已用完，19:05 恢复。',
    );

    const twoEmpty: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        ...oneEmpty.sources,
        {
          source_id: 'q_claude',
          vendor: 'anthropic',
          display_name: 'Anthropic',
          account_label: null,
          plan: 'team',
          fetched_at: localIso(0, 17, 55),
          state: 'ok',
          windows: [
            {
              id: 'w5h',
              kind: 'session',
              label: '5h',
              used_pct: 100,
              window_seconds: 18000,
              resets_at: localIso(0, 20, 30),
            },
          ],
        },
      ],
    };
    const subTwo = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: statuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 9,
      quotaRows: deriveQuotaRows(twoEmpty, NOW),
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', subTwo)).toBe(
      '4 位伙伴都有模型可用。2 个订阅已用完，最早 19:05 恢复。',
    );
  });

  it('reports low balance (< 3 days) as 3rd priority only when a partner stands on it, and never marks a partner stopped from balance=0', () => {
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

    // Even at amount 0, balance NEVER marks a partner stopped.
    const zeroBalance: BalanceSummary = {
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
            {
              currency: 'USD',
              amount: 0,
              topped_up: null,
              granted: null,
              daily_fall: 10,
              days_left: 0.2,
              state: 'ok',
              fetched_at: localIso(0, 17, 55),
              source_ids: ['src_relay_1'],
            },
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
      balanceSummary: zeroBalance,
    });
    expect(formatSubtitleText(tZh, 'zh', todaySub)).toBe(
      '4 位伙伴都有模型可用。中转站余额今天就会用完。',
    );
    expect(formatSubtitleText(tEn, 'en', todaySub)).toBe(
      "All 4 Bots have a model. The relay's balance runs out today.",
    );

    // Direct provider at 2.8 days (floored to 2) + unused relay at 1 day -> picks direct because partner stands on it.
    const directStatuses = TEAM.map((b) =>
      makeStatus(b.handle, { current_source: { id: 'src_ds', display_name: 'DeepSeek' } }),
    );
    const mixedBalance: BalanceSummary = {
      refresh_interval_seconds: 300,
      unsupported: [],
      pending: [],
      accounts: [
        {
          id: 'bal_unused_relay',
          kind: 'relay',
          host: 'relay.example.com',
          display_name: null,
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          balances: [
            {
              currency: 'USD',
              amount: 5,
              topped_up: null,
              granted: null,
              daily_fall: 4,
              days_left: 1.2,
              state: 'ok',
              fetched_at: localIso(0, 17, 55),
              source_ids: ['src_other'],
            },
          ],
          sources: [],
        },
        {
          id: 'bal_ds',
          kind: 'direct',
          host: 'api.deepseek.com',
          display_name: 'DeepSeek',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 55),
          balances: [
            {
              currency: 'CNY',
              amount: 86.4,
              topped_up: 80,
              granted: 6.4,
              daily_fall: 38.4,
              days_left: 2.25,
              state: 'ok',
              fetched_at: localIso(0, 17, 55),
              source_ids: ['src_ds'],
            },
          ],
          sources: [],
        },
      ],
    };
    const directSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: directStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: mixedBalance,
    });
    expect(formatSubtitleText(tZh, 'zh', directSub)).toBe(
      '4 位伙伴都有模型可用。DeepSeek 余额约够 2 天。',
    );
    expect(formatSubtitleText(tEn, 'en', directSub)).toBe(
      "All 4 Bots have a model. DeepSeek's balance lasts about 2 more days.",
    );

    // Stale low-balance accounts/entries must NOT produce an urgent subtitle warning.
    const staleBalance: BalanceSummary = {
      ...mixedBalance,
      accounts: mixedBalance.accounts.map((acc) => ({
        ...acc,
        state: 'stale',
        balances: acc.balances.map((entry) => ({ ...entry, state: 'stale' })),
      })),
    };
    const staleSub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: directStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 2,
      quotaRows: [],
      balanceSummary: staleBalance,
    });
    expect(formatSubtitleText(tZh, 'zh', staleSub)).toBe('4 位伙伴都有模型可用。');
  });

  it('respects healthy direct backends when Model Hub sources are empty', () => {
    const directStatuses = [
      makeStatus('main', { state: 'ok', current_source: null, usual: null }),
    ];
    const partners = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: directStatuses,
      agents: [],
      sources: [],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    const sub = deriveIntelligenceSubtitle({
      canReadModels: true,
      partners,
      botStatuses: directStatuses,
      botStatusesReady: true,
      sourcesReady: true,
      sourcesCount: 0,
      quotaRows: [],
      balanceSummary: null,
    });
    expect(formatSubtitleText(tZh, 'zh', sub)).toBe('歪比有模型可用。');
  });

  it('produces viewer subtitle with count and empty fallback', () => {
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
  });
});

describe('intelligenceState — partner fallback, quota, balance, and gateway', () => {
  it('falls back to VibeAgentBrief model/effort when /api/models/bots is absent and hides now-via on direct backends', () => {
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
    expect(fallbackRows[0].model).toBe('Claude Opus 5.6');
    expect(fallbackRows[0].effort).toBe('xhigh');
    expect(fallbackRows[0].stopped).toBeNull();

    // Direct backend: state ok, current_source null, usual false -> NO otherSource.
    const directRows = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: [makeStatus('main', { current_source: null, usual: false })],
      agents,
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(directRows[0].otherSource).toBeNull();

    // Fallback source: state ok, usual false, current_source set -> shows otherSource.
    const reroutedRows = derivePartnerRows({
      bots: [TEAM[0]],
      botStatuses: [
        makeStatus('main', {
          current_source: { id: 'src_anth', display_name: 'Anthropic' },
          usual: false,
        }),
      ],
      agents,
      sources: [makeSource('src_1')],
      displayName: (b) => b.display_name,
      now: NOW,
    });
    expect(reroutedRows[0].otherSource).toBe('Anthropic');
  });

  it('picks tightest quota window, disambiguates duplicate vendors, and sorts soonest-out first', () => {
    const windows: QuotaWindow[] = [
      { id: 'w_week', kind: 'weekly', label: 'weekly', used_pct: 52, window_seconds: 604800, resets_at: localIso(2, 22, 0) },
      { id: 'w_5h', kind: 'session', label: '5h', used_pct: 12, window_seconds: 18000, resets_at: localIso(0, 21, 0) },
    ];
    expect(pickTightestQuotaWindow(windows, NOW)?.id).toBe('w_week');

    const summary: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        {
          source_id: 's_oai_1',
          vendor: 'openai',
          display_name: '个人',
          account_label: 'a@example.com',
          plan: 'chatgpt_pro',
          fetched_at: localIso(0, 17, 50),
          state: 'ok',
          windows: [{ id: 'w1', kind: 'weekly', label: 'weekly', used_pct: 6, window_seconds: 604800, resets_at: localIso(3, 22, 16) }],
        },
        {
          source_id: 's_oai_2',
          vendor: 'openai',
          display_name: 'OpenAI',
          account_label: 'work@example.com',
          plan: 'chatgpt_plus',
          fetched_at: localIso(0, 17, 50),
          state: 'ok',
          windows: [{ id: 'w2', kind: 'session', label: '5h', used_pct: 29, window_seconds: 18000, resets_at: localIso(0, 21, 40) }],
        },
        {
          source_id: 's_oai_3',
          vendor: 'openai',
          display_name: 'OpenAI',
          account_label: null,
          plan: null,
          fetched_at: null,
          state: 'unsupported',
          windows: [],
        },
        {
          source_id: 's_gem',
          vendor: 'gemini',
          display_name: 'Gemini',
          account_label: null,
          plan: null,
          fetched_at: localIso(0, 17, 55),
          state: 'ok',
          windows: [{ id: 'w3', kind: 'session', label: '5h', used_pct: 100, window_seconds: 18000, resets_at: localIso(0, 19, 5) }],
          reset_cards: {
            state: 'ok',
            lock: null,
            cards: [
              { kind: 'session', count: 2, expires_at: null, stated: true, usable: true, blocked: null, blocked_until: null },
            ],
          },
        },
      ],
    };

    const rows = deriveQuotaRows(summary, NOW);
    // Exhausted Gemini comes first, then OpenAI 71% left, then OpenAI 94% left, then nodata at bottom.
    expect(rows.map((r) => r.id)).toEqual(['s_gem', 's_oai_2', 's_oai_1', 's_oai_3']);
    expect(rows[0].cards).toBe(2);
    expect(rows[0].account).toBeNull();
    expect(rows[1].account).toEqual({ kind: 'text', text: 'work@example.com' });
    expect(rows[2].account).toEqual({ kind: 'text', text: '个人' });
    expect(rows[3].account).toEqual({ kind: 'fallback_index', index: 1 });
    expect(rows[3].state).toBe('nodata');
  });

  it('formats negative amounts with sign and red flag, never sums balances, skips error accounts, and picks tightest finite limit', () => {
    expect(formatCurrencyAmount('USD', -12.5)).toEqual({ text: '-$12.50', negative: true });
    expect(formatCurrencyAmount('CNY', 86.4)).toEqual({ text: '¥86.40', negative: false });
    expect(formatCurrencyAmount('CNY', -0.5)).toEqual({ text: '-¥0.50', negative: true });

    const errorAccount: BalanceAccount = {
      id: 'bal_err',
      kind: 'relay',
      host: 'broken.example.com',
      display_name: null,
      state: 'error',
      error_key: 'network',
      fetched_at: null,
      balances: [],
      sources: [],
    };
    const twoBalancesRelay: BalanceAccount = {
      id: 'bal_two',
      kind: 'relay',
      host: 'relay.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 50),
      balances: [
        { currency: 'USD', amount: 128.4, topped_up: null, granted: null, daily_fall: 14, days_left: 9.7, state: 'ok', fetched_at: localIso(0, 17, 50), source_ids: ['s1'] },
        { currency: 'USD', amount: -4.2, topped_up: null, granted: null, daily_fall: null, days_left: null, state: 'ok', fetched_at: localIso(0, 17, 50), source_ids: ['s2'] },
      ],
      sources: [],
    };
    const limitRelay: BalanceAccount = {
      id: 'bal_lim',
      kind: 'relay',
      host: 'limit.example.net',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 50),
      balances: [],
      sources: [
        {
          source_id: 's3',
          display_name: 'Relay Lim',
          vendor: 'openai',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 50),
          basis: 'key_limit',
          limits: [
            { period: '30d', limit: null, used: 10, remaining: null, used_pct: null, resets_at: null },
            { period: '1d', limit: 50, used: 19, remaining: 31, used_pct: 38, resets_at: localIso(1, 0, 0) },
          ],
          expires_at: null,
          expiry_known: false,
          today_spend: 19,
          month_spend: 120,
          currency: 'USD',
        },
      ],
    };

    const tightest = pickTightestBalanceLimit(limitRelay.sources, NOW);
    expect(tightest).toEqual({
      period: '1d',
      leftPct: 62,
      resets: describeResetClock(localIso(1, 0, 0), NOW),
    });

    const rows = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [errorAccount, limitRelay, twoBalancesRelay], unsupported: [], pending: [] },
      NOW,
    );
    expect(rows.map((r) => r.id)).toEqual(['bal_two', 'bal_lim']);
    expect(rows[0].amounts).toEqual([
      { text: '$128.40', negative: false },
      { text: '-$4.20', negative: true },
    ]);
    // 9.7 floors to 9.
    expect(rows[0].lastsDays).toBe(9);
    expect(rows[0].to).toBe('/settings/models?balance=bal_two');
    expect(rows[1].limit?.leftPct).toBe(62);
    expect(rows[1].to).toBe('/settings/models?balance=bal_lim');
  });

  it('treats used_pct=null as unlimited and supports share-only plans (limit=null with numeric used_pct)', () => {
    const shareOnlyPlan: BalanceAccount = {
      id: 'bal_zhipu',
      kind: 'direct',
      host: 'open.bigmodel.cn',
      display_name: 'Zhipu AI',
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 50),
      balances: [],
      sources: [
        {
          source_id: 'src_zhipu',
          display_name: 'Zhipu AI',
          vendor: 'zhipuai',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 50),
          basis: 'plan',
          limits: [
            // Unlimited (`used_pct: null`) must be ignored even when `limit` is numeric.
            { period: '30d', limit: 100, used: 0, remaining: null, used_pct: null, resets_at: null },
            // Share-only plan (`limit: null` + numeric `used_pct`): shows 65% left, no money.
            { period: '5h', limit: null, used: 0, remaining: null, used_pct: 35, resets_at: localIso(0, 21, 0) },
          ],
          expires_at: null,
          expiry_known: false,
          today_spend: null,
          month_spend: null,
          currency: null,
        },
      ],
    };
    const unlimitedOnly: BalanceAccount = {
      id: 'bal_unlim',
      kind: 'relay',
      host: 'unlimited.example.net',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: localIso(0, 17, 50),
      balances: [],
      sources: [
        {
          source_id: 'src_u',
          display_name: 'Unlimited',
          vendor: 'openai',
          state: 'ok',
          error_key: null,
          fetched_at: localIso(0, 17, 50),
          basis: 'key_limit',
          limits: [{ period: '30d', limit: null, used: 12, remaining: null, used_pct: null, resets_at: null }],
          expires_at: null,
          expiry_known: false,
          today_spend: null,
          month_spend: null,
          currency: 'USD',
        },
      ],
    };

    expect(pickTightestBalanceLimit(unlimitedOnly.sources, NOW)).toBeNull();
    const rows = deriveBalanceRows(
      { refresh_interval_seconds: 300, accounts: [unlimitedOnly, shareOnlyPlan], unsupported: [], pending: [] },
      NOW,
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].id).toBe('bal_zhipu');
    expect(rows[0].amounts).toEqual([]);
    expect(rows[0].limit?.leftPct).toBe(65);
    expect(rows[0].limit?.period).toBe('5h');
    expect(rows[0].to).toBe('/settings/models?source=src_zhipu');
  });

  it('produces all four gateway sentences and treats cooldown as self-healing (not failing)', () => {
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(null))).toBe('暂时读不到');
    expect(formatGatewayStateText(tZh, deriveGatewaySummary([]))).toBe('还没有来源');

    const healthyWithCooldown = [
      makeSource('s1', { state: { status: 'active' } }),
      makeSource('s2', {
        state: { status: 'cooldown' },
        models: [{ id: 'gemini-4-neon', display_name: 'Gemini 4 Neon', origin: 'discovered' }],
      }),
    ];
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(healthyWithCooldown))).toBe(
      '2 个模型 · 2 个来源，都正常',
    );

    const failing = [
      ...healthyWithCooldown,
      makeSource('s3', { state: { status: 'needs_action' } }),
    ];
    expect(formatGatewayStateText(tZh, deriveGatewaySummary(failing))).toBe('1 个来源出错');
  });
});
