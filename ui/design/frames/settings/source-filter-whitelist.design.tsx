// Shipped design frames for Settings › Experimental › Information cocoon session whitelist
// (docs/plans/vibey-source-filter-session-whitelist.md).
//
// Renders the shipped `SettingsExperimentalPage` and `SettingsSourceFilterPage` (including
// `SessionWhitelistPickerDialog`) directly from API fixtures and Playwright interaction steps.
// All fixtures are clean synthetic demo sessions (no personal history, secrets, mnemonics,
// passphrases, or quiz content).
import {
  SettingsExperimentalPage,
  SettingsSourceFilterPage,
} from '@/components/settings/experimental/SettingsExperimentalPages';
import type {
  SourceFilterScope,
  SourceFilterSessionEntry,
  SourceFilterStatus,
} from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const DIR = '/Users/demo/.avibe/hooks/source_filter';
const at = (minutesAgo: number) => new Date(DESIGN_NOW - minutesAgo * 60_000).toISOString();

const HOOKS_ON: SourceFilterStatus['hooks'] = {
  before_search: { found: true, last_failure: null, last_block: null },
  after_search: { found: true, last_failure: null, last_block: null },
  before_fetch: { found: false, last_failure: null, last_block: null },
  after_read: { found: true, last_failure: null, last_block: null },
  after_bash: { found: false, last_failure: null, last_block: null },
  after_fetch: {
    found: true,
    last_failure: { at: at(28), reason: 'it timed out after 600 s' },
    last_block: null,
  },
};

const HOOKS_OFF: SourceFilterStatus['hooks'] = {
  before_search: { found: false, last_failure: null, last_block: null },
  after_search: { found: false, last_failure: null, last_block: null },
  before_fetch: { found: false, last_failure: null, last_block: null },
  after_fetch: { found: false, last_failure: null, last_block: null },
  after_read: { found: false, last_failure: null, last_block: null },
  after_bash: { found: false, last_failure: null, last_block: null },
};

// Clean synthetic sessions covering:
// - same-title disambiguation (two sessions both titled "Q4 competitor research")
// - Bot permanent session on Vibey
// - IM session on Vibey
// - Background session on Vibey (opt-in toggle)
// - Non-Vibey sessions (Claude Code & Antigravity), shown disabled when matched by search
// - Archived Vibey session retained in saved list (shown inactive, removable)
const SES_MARKET: SourceFilterSessionEntry = {
  id: 'ses_wk92m4x7a1p',
  title: 'Q4 competitor research',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'project',
  scope_id: 'avibe::project::proj_market',
  scope_label: 'Market Research',
  platform: 'avibe',
  last_active_at: at(12),
  visibility: 'foreground',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SES_BOT: SourceFilterSessionEntry = {
  id: 'ses_research_bot',
  title: 'Research Radar',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'bot',
  scope_id: 'avibe::bot::research_radar',
  scope_label: null,
  platform: 'avibe',
  last_active_at: at(180),
  visibility: 'foreground',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SES_PRODUCT: SourceFilterSessionEntry = {
  id: 'ses_p3r8n2k5v9q',
  title: 'Q4 competitor research',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'project',
  scope_id: 'avibe::project::proj_product',
  scope_label: 'Product Planning',
  platform: 'avibe',
  last_active_at: at(60 * 24),
  visibility: 'foreground',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SES_SLACK: SourceFilterSessionEntry = {
  id: 'ses_im74c6b2d8e',
  title: '#industry-feed',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'im',
  scope_id: 'slack::channel::C04FEED',
  scope_label: null,
  platform: 'slack',
  last_active_at: at(60 * 48),
  visibility: 'foreground',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SES_BACKGROUND: SourceFilterSessionEntry = {
  id: 'ses_bg51t9f3h6w',
  title: 'Q4 competitor digest',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'background',
  scope_id: 'avibe::project::proj_market',
  scope_label: 'Market Research',
  platform: 'avibe',
  last_active_at: at(45),
  visibility: 'background',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SES_CLAUDE: SourceFilterSessionEntry = {
  id: 'ses_cc28z4j6m0r',
  title: 'Q4 competitor scripts',
  backend: 'claude',
  agent_name: 'claude',
  kind: 'project',
  scope_id: 'avibe::project::proj_tools',
  scope_label: 'Data Tools',
  platform: 'avibe',
  last_active_at: at(60),
  visibility: 'foreground',
  status: 'active',
  selectable: false,
  inactive_reason: 'unsupported_backend',
};

const SES_ARCHIVED: SourceFilterSessionEntry = {
  id: 'ses_ar15k8p2w3y',
  title: 'Legacy industry report',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'project',
  scope_id: 'avibe::project::proj_market',
  scope_label: 'Market Research',
  platform: 'avibe',
  last_active_at: at(60 * 24 * 17),
  visibility: 'foreground',
  status: 'archived',
  selectable: false,
  inactive_reason: 'archived',
};

const SELECTED_TWO = [SES_MARKET, SES_BOT];
const SELECTED_WITH_ARCHIVED = [SES_MARKET, SES_BOT, SES_ARCHIVED];
const RECENT_FOREGROUND = [SES_MARKET, SES_BOT, SES_PRODUCT, SES_SLACK];
const RECENT_WITH_BACKGROUND = [SES_MARKET, SES_BOT, SES_PRODUCT, SES_SLACK, SES_BACKGROUND];
const SEARCH_MATCH_Q4 = [SES_MARKET, SES_PRODUCT, SES_BACKGROUND, SES_CLAUDE];

function makeStatus(opts: {
  enabled: boolean;
  scope: SourceFilterScope;
  selected: SourceFilterSessionEntry[];
}): SourceFilterStatus {
  const eligibleCount = opts.selected.filter(
    (entry) => entry.selectable && entry.status === 'active' && entry.inactive_reason === null,
  ).length;
  return {
    enabled: opts.enabled,
    mode: 'scripts',
    simple: {
      tools: ['web_search', 'web_fetch'],
      model: '',
      effort: null,
      prompt: '',
      on_failure: 'block',
    },
    simple_ready: false,
    x_search_supported: true,
    dir: DIR,
    hooks: opts.enabled ? HOOKS_ON : HOOKS_OFF,
    scope: opts.scope,
    session_ids: opts.selected.map((entry) => entry.id),
    selected_sessions: opts.selected,
    selected_count: opts.selected.length,
    eligible_count: eligibleCount,
  };
}

function whitelistFixtures(status: SourceFilterStatus, extraApi: Record<string, unknown> = {}) {
  return settingsFixtures({
    '/api/settings/experimental/source-filter': { ok: true, ...status },
    '/api/settings/experimental/source-filter/sessions?include_background=false&page=1&limit=50': {
      ok: true,
      sessions: RECENT_FOREGROUND,
      next_page: null,
    },
    '/api/settings/experimental/source-filter/sessions?include_background=true&page=1&limit=50': {
      ok: true,
      sessions: RECENT_WITH_BACKGROUND,
      next_page: null,
    },
    '/api/settings/experimental/source-filter/sessions?q=Q4&include_background=true&page=1&limit=50': {
      ok: true,
      sessions: SEARCH_MATCH_Q4,
      next_page: null,
    },
    '/api/settings/experimental/source-filter/sessions?q=audit-q4&include_background=false&page=1&limit=50': {
      ok: true,
      sessions: [],
      next_page: null,
    },
    '/api/settings/experimental/source-filter/sessions': {
      ok: true,
      sessions: RECENT_FOREGROUND,
      next_page: null,
    },
    ...extraApi,
  });
}

type Device = 'phone' | 'desktop';
const size = (device: Device, height: number) => (device === 'phone' ? { ...IPHONE_17_PRO, height } : { width: 1440, height });

const OPEN_PICKER: FrameStep[] = [
  'role=button[name="{t:settings.experimental.sourceFilter.scope.chooseSessions}"]',
];

const OPEN_PICKER_SEARCH_Q4: FrameStep[] = [
  ...OPEN_PICKER,
  'role=switch[name="{t:settings.experimental.sourceFilter.picker.includeBackground}"]',
  { fill: 'role=textbox[name="{t:settings.experimental.sourceFilter.picker.searchLabel}"]', text: 'Q4' },
];

const OPEN_PICKER_NO_RESULTS: FrameStep[] = [
  ...OPEN_PICKER,
  { fill: 'role=textbox[name="{t:settings.experimental.sourceFilter.picker.searchLabel}"]', text: 'audit-q4' },
];

const listFrame = (
  name: string,
  device: Device,
  title: string,
  height: number,
  status: SourceFilterStatus,
): FrameSpec => ({
  name,
  title,
  ...size(device, height),
  status: 'shipped',
  route: '/settings/experimental',
  fixtures: whitelistFixtures(status),
  render: settingsPage('experimental', <SettingsExperimentalPage />),
});

const detailFrame = (
  name: string,
  device: Device,
  title: string,
  height: number,
  status: SourceFilterStatus,
  interaction?: { click?: FrameStep[]; wait?: number },
): FrameSpec => ({
  name,
  title,
  ...size(device, height),
  status: 'shipped',
  route: '/settings/experimental/source-filter',
  fixtures: whitelistFixtures(status),
  ...(interaction?.click ? { click: interaction.click } : {}),
  ...(interaction?.wait ? { wait: interaction.wait } : {}),
  render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
});

const STATUS_SELECTED_TWO = makeStatus({ enabled: true, scope: 'selected', selected: SELECTED_TWO });
const STATUS_SELECTED_WITH_ARCHIVED = makeStatus({ enabled: true, scope: 'selected', selected: SELECTED_WITH_ARCHIVED });
const STATUS_EMPTY = makeStatus({ enabled: true, scope: 'selected', selected: [] });
const STATUS_ALL = makeStatus({ enabled: true, scope: 'all', selected: SELECTED_TWO });
const STATUS_OFF_REMEMBERED = makeStatus({ enabled: false, scope: 'selected', selected: SELECTED_TWO });

const designFrames = frames([
  // Experimental list row with scope-aware status badges (Off is covered by source-filter.design.tsx).
  listFrame('desktop-list-selected', 'desktop', '桌面 · 实验性列表 · 已开启（指定 2 个会话）', 720, STATUS_SELECTED_TWO),
  listFrame('desktop-list-empty', 'desktop', '桌面 · 实验性列表 · 已开启（未选会话）', 720, STATUS_EMPTY),
  listFrame('desktop-list-all', 'desktop', '桌面 · 实验性列表 · 已开启（所有会话）', 720, STATUS_ALL),
  listFrame('phone-list-selected', 'phone', '手机 · 实验性列表 · 已开启（指定 2 个会话）', IPHONE_17_PRO.height, STATUS_SELECTED_TWO),

  // Main detail page states (desktop).
  detailFrame('desktop-selected', 'desktop', '桌面 · 信息茧房 · 指定会话（已选 3 个，含 1 条已归档）', 1250, STATUS_SELECTED_WITH_ARCHIVED),
  detailFrame('desktop-empty', 'desktop', '桌面 · 信息茧房 · 指定会话（空白名单 / 零选择）', 1080, STATUS_EMPTY),
  detailFrame('desktop-all-sessions', 'desktop', '桌面 · 信息茧房 · 所有会话（兼容旧全局模式）', 1060, STATUS_ALL),
  detailFrame('desktop-off-remembered', 'desktop', '桌面 · 信息茧房 · 关闭总开关（保留已选记忆）', 760, STATUS_OFF_REMEMBERED),

  // Session search & multi-select picker states (desktop).
  detailFrame('desktop-picker', 'desktop', '桌面 · 选择会话弹层 · 已选置顶 + 最近 Vibey 会话（含同名区分）', 880, STATUS_SELECTED_TWO, {
    click: OPEN_PICKER,
  }),
  detailFrame('desktop-picker-search', 'desktop', '桌面 · 选择会话弹层 · 搜索命中（同名区分 + 后台会话 + 非 Vibey 不可选）', 880, STATUS_SELECTED_TWO, {
    click: OPEN_PICKER_SEARCH_Q4,
    wait: 350,
  }),
  detailFrame('desktop-picker-no-results', 'desktop', '桌面 · 选择会话弹层 · 搜索无结果（保留已选计数）', 880, STATUS_SELECTED_TWO, {
    click: OPEN_PICKER_NO_RESULTS,
    wait: 350,
  }),

  // Narrow / mobile states (iPhone 17 Pro width 402).
  detailFrame('phone-selected', 'phone', '手机 · 信息茧房 · 指定会话（已选 2 个 + 脚本区）', 1440, STATUS_SELECTED_TWO),
  detailFrame('phone-empty', 'phone', '手机 · 信息茧房 · 指定会话（空白名单）', IPHONE_17_PRO.height, STATUS_EMPTY),
  detailFrame('phone-picker', 'phone', '手机 · 选择会话底部抽屉 · 搜索命中（同名识别 + 非 Vibey 禁用）', IPHONE_17_PRO.height, STATUS_SELECTED_TWO, {
    click: OPEN_PICKER_SEARCH_Q4,
    wait: 350,
  }),
]);

export default designFrames;
