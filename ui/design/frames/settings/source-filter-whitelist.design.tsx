// Approved design frames for Settings › Experimental › Information cocoon session whitelist
// (owner approved 2026-11-29; docs/plans/vibey-source-filter-session-whitelist.md).
//
// Keeps the shipped global frames in `source-filter.design.tsx` intact. All fixtures here are
// synthetic demo sessions (no personal history, secrets, mnemonics, passphrases, or quiz content).
import type { SourceFilterStatus } from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec } from '../../frame';
import {
  ProposedSettingsExperimentalListPage,
  ProposedSettingsSourceFilterPage,
  type CocoonSessionItem,
  type SourceFilterWhitelistState,
} from '../../kit/source-filter-whitelist';
import { DESIGN_NOW } from '../../shell/clock';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const DIR = '/Users/demo/.avibe/hooks/source_filter';

const HOOKS_ON: SourceFilterStatus['hooks'] = {
  before_search: { found: true, last_failure: null },
  after_search: { found: true, last_failure: null },
  before_fetch: { found: false, last_failure: null },
  after_read: { found: true, last_failure: null },
  after_bash: { found: false, last_failure: null },
  after_fetch: {
    found: true,
    last_failure: { at: new Date(DESIGN_NOW - 28 * 60_000).toISOString(), reason: 'it timed out after 600 s' },
  },
};

const HOOKS_OFF: SourceFilterStatus['hooks'] = {
  before_search: { found: false, last_failure: null },
  after_search: { found: false, last_failure: null },
  before_fetch: { found: false, last_failure: null },
  after_fetch: { found: false, last_failure: null },
  after_read: { found: false, last_failure: null },
  after_bash: { found: false, last_failure: null },
};

const statusOn: SourceFilterStatus = { enabled: true, dir: DIR, hooks: HOOKS_ON };
const statusOff: SourceFilterStatus = { enabled: false, dir: DIR, hooks: HOOKS_OFF };

// Clean synthetic sessions covering:
// - same-title disambiguation (two sessions both titled "季度竞品调研" / "Q4 competitor research")
// - Bot fixed session on Vibey
// - IM session on Vibey
// - Background session on Vibey (opt-in toggle)
// - Non-Vibey sessions (Claude Code & Antigravity), shown disabled when matched by search
const DEMO_SESSIONS: CocoonSessionItem[] = [
  {
    id: 'ses_wk92m4x7a1p',
    titleZh: '季度竞品调研',
    titleEn: 'Q4 competitor research',
    contextZh: '市场研究',
    contextEn: 'Market Research',
    activeAtZh: '12 分钟前',
    activeAtEn: '12m ago',
    kind: 'project',
    backend: 'vibey',
    backendLabel: 'Vibey',
  },
  {
    id: 'ses_research_bot',
    titleZh: '资料雷达',
    titleEn: 'Research Radar',
    contextZh: '伙伴固定会话',
    contextEn: 'Bot session',
    activeAtZh: '3 小时前',
    activeAtEn: '3h ago',
    kind: 'bot',
    backend: 'vibey',
    backendLabel: 'Vibey',
  },
  {
    id: 'ses_p3r8n2k5v9q',
    titleZh: '季度竞品调研',
    titleEn: 'Q4 competitor research',
    contextZh: '产品规划',
    contextEn: 'Product Planning',
    activeAtZh: '昨天 16:40',
    activeAtEn: 'Yesterday 16:40',
    kind: 'project',
    backend: 'vibey',
    backendLabel: 'Vibey',
  },
  {
    id: 'ses_im74c6b2d8e',
    titleZh: '#industry-feed',
    titleEn: '#industry-feed',
    contextZh: 'Slack',
    contextEn: 'Slack',
    activeAtZh: '2 天前',
    activeAtEn: '2d ago',
    kind: 'im',
    backend: 'vibey',
    backendLabel: 'Vibey',
  },
  {
    id: 'ses_bg51t9f3h6w',
    titleZh: '每日竞品调研汇总',
    titleEn: 'Daily competitor research digest',
    contextZh: '市场研究',
    contextEn: 'Market Research',
    activeAtZh: '45 分钟前',
    activeAtEn: '45m ago',
    kind: 'background',
    backend: 'vibey',
    backendLabel: 'Vibey',
  },
  {
    id: 'ses_cc28z4j6m0r',
    titleZh: '季度竞品调研（脚本原型）',
    titleEn: 'Q4 competitor research (scripts)',
    contextZh: '数据工具',
    contextEn: 'Data Tools',
    activeAtZh: '1 小时前',
    activeAtEn: '1h ago',
    kind: 'project',
    backend: 'claude',
    backendLabel: 'Claude Code',
  },
  {
    id: 'ses_ag91q7v2n4x',
    titleZh: '官网落地页视觉改版',
    titleEn: 'Landing page visual refresh',
    contextZh: '官网改版',
    contextEn: 'Website Refresh',
    activeAtZh: '4 小时前',
    activeAtEn: '4h ago',
    kind: 'project',
    backend: 'antigravity',
    backendLabel: 'Antigravity',
  },
  {
    id: 'ses_ar15k8p2w3y',
    titleZh: '旧版行业报告整理',
    titleEn: 'Legacy industry report',
    contextZh: '市场研究',
    contextEn: 'Market Research',
    activeAtZh: '11 月 12 日',
    activeAtEn: 'Nov 12',
    kind: 'project',
    backend: 'vibey',
    backendLabel: 'Vibey',
    archived: true,
  },
];

const SELECTED_TWO = ['ses_wk92m4x7a1p', 'ses_research_bot'];
const SELECTED_WITH_ARCHIVED = ['ses_wk92m4x7a1p', 'ses_research_bot', 'ses_ar15k8p2w3y'];

// Finalized Product copy for the shipped `settings.experimental.sourceFilter.usageNote` key
// (ui/design/AGENTS.md): stays in frame `copy` fixture until implementation moves it to `src/i18n`.
const PROPOSED_USAGE_NOTE = {
  zh: '开启后，适用的 Vibey 会话改用 Avibe 的搜索工具，web_search、web_fetch、read 和 bash 都会先经过你的脚本。脚本可能调用模型，会让这些会话变慢，建议只在需要的会话里开启。',
  en: "When on, the Vibey sessions it applies to use Avibe's search tools, and web_search, web_fetch, read and bash pass through your scripts first. Scripts may call a model and slow those sessions down, so turn it on only where you need it.",
};

type Device = 'phone' | 'desktop';
const size = (device: Device, height: number) => (device === 'phone' ? { ...IPHONE_17_PRO, height } : { width: 1440, height });

const baseFixtures = settingsFixtures({}, {
  copy: {
    'settings.experimental.sourceFilter.usageNote': PROPOSED_USAGE_NOTE,
  },
});

const listFrame = (
  name: string,
  device: Device,
  title: string,
  height: number,
  props: { enabled: boolean; scope: 'selected' | 'all'; selectedCount: number },
): FrameSpec => ({
  name,
  title,
  ...size(device, height),
  status: 'approved',
  route: '/settings/experimental',
  fixtures: baseFixtures,
  render: settingsPage('experimental', <ProposedSettingsExperimentalListPage {...props} />),
});

const detailFrame = (
  name: string,
  device: Device,
  title: string,
  height: number,
  state: SourceFilterWhitelistState,
): FrameSpec => ({
  name,
  title,
  ...size(device, height),
  status: 'approved',
  route: '/settings/experimental/source-filter',
  fixtures: baseFixtures,
  render: settingsPage('experimental/source-filter', <ProposedSettingsSourceFilterPage state={state} />),
});

const designFrames = frames([
  // Experimental list row with scope-aware status badges (Off is covered by shipped source-filter.design.tsx).
  listFrame('desktop-list-selected', 'desktop', '桌面 · 实验性列表 · 已开启（指定 2 个会话）', 720, {
    enabled: true,
    scope: 'selected',
    selectedCount: 2,
  }),
  listFrame('desktop-list-empty', 'desktop', '桌面 · 实验性列表 · 已开启（未选会话）', 720, {
    enabled: true,
    scope: 'selected',
    selectedCount: 0,
  }),
  listFrame('desktop-list-all', 'desktop', '桌面 · 实验性列表 · 已开启（所有会话）', 720, {
    enabled: true,
    scope: 'all',
    selectedCount: 2,
  }),
  listFrame('phone-list-selected', 'phone', '手机 · 实验性列表 · 已开启（指定 2 个会话）', IPHONE_17_PRO.height, {
    enabled: true,
    scope: 'selected',
    selectedCount: 2,
  }),

  // Main detail page states (desktop).
  detailFrame('desktop-selected', 'desktop', '桌面 · 信息茧房 · 指定会话（已选 3 个，含 1 条已归档）', 1250, {
    status: statusOn,
    scope: 'selected',
    selectedIds: SELECTED_WITH_ARCHIVED,
    sessions: DEMO_SESSIONS,
  }),
  detailFrame('desktop-empty', 'desktop', '桌面 · 信息茧房 · 指定会话（空白名单 / 零选择）', 1080, {
    status: statusOn,
    scope: 'selected',
    selectedIds: [],
    sessions: DEMO_SESSIONS,
  }),
  detailFrame('desktop-all-sessions', 'desktop', '桌面 · 信息茧房 · 所有会话（兼容旧全局模式）', 1060, {
    status: statusOn,
    scope: 'all',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
  }),
  detailFrame('desktop-off-remembered', 'desktop', '桌面 · 信息茧房 · 关闭总开关（保留已选白名单记忆）', 760, {
    status: statusOff,
    scope: 'selected',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
  }),

  // Session search & multi-select picker states (desktop).
  detailFrame('desktop-picker', 'desktop', '桌面 · 选择会话弹层 · 已选置顶 + 最近 Vibey 会话（含同名区分）', 880, {
    status: statusOn,
    scope: 'selected',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
    pickerOpen: true,
    pickerQuery: '',
    includeBackground: false,
  }),
  detailFrame('desktop-picker-search', 'desktop', '桌面 · 选择会话弹层 · 搜索命中（同名区分 + 后台会话 + 非 Vibey 不可选）', 880, {
    status: statusOn,
    scope: 'selected',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
    pickerOpen: true,
    pickerQuery: { zh: '竞品调研', en: 'competitor research' },
    includeBackground: true,
  }),
  detailFrame('desktop-picker-no-results', 'desktop', '桌面 · 选择会话弹层 · 搜索无结果（保留已选计数）', 880, {
    status: statusOn,
    scope: 'selected',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
    pickerOpen: true,
    pickerQuery: { zh: '财务审计', en: 'audit-q4' },
    includeBackground: false,
  }),

  // Narrow / mobile states (iPhone 17 Pro width 402).
  detailFrame('phone-selected', 'phone', '手机 · 信息茧房 · 指定会话（已选 2 个 + 脚本区）', 1440, {
    status: statusOn,
    scope: 'selected',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
  }),
  detailFrame('phone-empty', 'phone', '手机 · 信息茧房 · 指定会话（空白名单）', IPHONE_17_PRO.height, {
    status: statusOn,
    scope: 'selected',
    selectedIds: [],
    sessions: DEMO_SESSIONS,
  }),
  detailFrame('phone-picker', 'phone', '手机 · 选择会话底部抽屉 · 搜索命中（同名识别 + 非 Vibey 禁用）', IPHONE_17_PRO.height, {
    status: statusOn,
    scope: 'selected',
    selectedIds: SELECTED_TWO,
    sessions: DEMO_SESSIONS,
    pickerOpen: true,
    pickerQuery: { zh: '竞品调研', en: 'competitor research' },
    includeBackground: true,
  }),
]);

export default designFrames;
