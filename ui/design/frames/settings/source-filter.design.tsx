// Settings › Experimental › Information cocoon (docs/plans/vibey-source-filter-hooks.md). Experimental is a list of
// experiments; Information cocoon is one row that opens its own page (owner decision 2026-11-27). The page shows the
// switch and usage note (native search off; scripts may call models and slow the Agent, so leave
// it off for everyday use), the guide link and, when on, the hook folder and clickable script names (existing Editor
// app, rooted at that folder; opening never creates or runs a hook). The phone's section list with the
// new row is settings/sections/phone. The failure shown is an example.
import {
  SettingsExperimentalPage,
  SettingsSourceFilterPage,
} from '@/components/settings/experimental/SettingsExperimentalPages';
import type { SourceFilterStatus } from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const DIR = '/Users/demo/.avibe/hooks/source_filter';
const EMPTY_SIMPLE = {
  tools: ['web_search' as const, 'web_fetch' as const],
  model: '',
  effort: null,
  prompt: '',
  on_failure: 'block' as const,
};

const off: SourceFilterStatus = {
  enabled: false,
  mode: 'scripts',
  simple: EMPTY_SIMPLE,
  simple_ready: false,
  x_search_supported: true,
  dir: DIR,
  hooks: {
    before_search: { found: false, last_failure: null, last_block: null },
    after_search: { found: false, last_failure: null, last_block: null },
    before_fetch: { found: false, last_failure: null, last_block: null },
    after_fetch: { found: false, last_failure: null, last_block: null },
    after_read: { found: false, last_failure: null, last_block: null },
    after_bash: { found: false, last_failure: null, last_block: null },
  },
  scope: 'selected',
  session_ids: [],
  selected_sessions: [],
  selected_count: 0,
  eligible_count: 0,
};
// On, with each state a script shows: found, not found (skipped), and a last run that failed.
const on: SourceFilterStatus = {
  enabled: true,
  mode: 'scripts',
  simple: EMPTY_SIMPLE,
  simple_ready: false,
  x_search_supported: true,
  dir: DIR,
  hooks: {
    before_search: { found: true, last_failure: null, last_block: null },
    after_search: { found: true, last_failure: null, last_block: null },
    before_fetch: { found: false, last_failure: null, last_block: null },
    after_read: { found: true, last_failure: null, last_block: null },
    after_bash: { found: false, last_failure: null, last_block: null },
    after_fetch: {
      found: true,
      last_failure: { at: new Date(DESIGN_NOW - 28 * 60_000).toISOString(), reason: 'it timed out after 600 s' },
      last_block: null,
    },
  },
  scope: 'all',
  session_ids: [],
  selected_sessions: [],
  selected_count: 0,
  eligible_count: 0,
};

// On, with all four latest-block card states:
// (1) only a latest block + reason (before_search),
// (2) only a latest block with no reason (after_read),
// (3) both a failure and a block, failure first (after_fetch),
// (4) neither failure nor block (after_search found; before_fetch & after_bash not found).
const withBlocks: SourceFilterStatus = {
  ...on,
  hooks: {
    before_search: {
      found: true,
      last_failure: null,
      last_block: {
        tool: 'web_search',
        at: new Date(DESIGN_NOW - 12 * 60_000).toISOString(),
        reason: '命中屏蔽域名列表（规则 #3）：当前查询包含未授权的内部竞品文档域名，且未命中白名单豁免条件，已按本地策略拦截本次外部搜索请求，请在脚本配置中核对允许访问的来源后再试',
      },
    },
    after_search: { found: true, last_failure: null, last_block: null },
    before_fetch: { found: false, last_failure: null, last_block: null },
    after_fetch: {
      found: true,
      last_failure: { at: new Date(DESIGN_NOW - 28 * 60_000).toISOString(), reason: 'it timed out after 600 s' },
      last_block: {
        tool: 'web_fetch',
        at: new Date(DESIGN_NOW - 45 * 60_000).toISOString(),
        reason: '页面含未授权内网片段',
      },
    },
    after_read: {
      found: true,
      last_failure: null,
      last_block: {
        tool: 'read',
        at: new Date(DESIGN_NOW - 5 * 60_000).toISOString(),
        reason: '',
      },
    },
    after_bash: { found: false, last_failure: null, last_block: null },
  },
};

const fixtures = (status: SourceFilterStatus) => settingsFixtures({
  '/api/settings/experimental/source-filter': { ok: true, ...status },
});

type Device = 'phone' | 'desktop';
const size = (device: Device, height: number) => (device === 'phone' ? { ...IPHONE_17_PRO, height } : { width: 1440, height });

const list = (device: Device, status: SourceFilterStatus, title: string, height: number): FrameSpec => ({
  name: `${device}-list-${status.enabled ? 'on' : 'off'}`,
  title,
  ...size(device, height),
  status: 'shipped',
  route: '/settings/experimental',
  fixtures: fixtures(status),
  render: settingsPage('experimental', <SettingsExperimentalPage />),
});

const page = (device: Device, status: SourceFilterStatus, title: string, height: number): FrameSpec => ({
  name: `${device}-${status.enabled ? 'on' : 'off'}`,
  title,
  ...size(device, height),
  status: 'shipped',
  route: '/settings/experimental/source-filter',
  fixtures: fixtures(status),
  render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
});

const designFrames = frames([
  list('phone', off, '手机 · 实验性 · 项目列表（信息茧房关闭）', IPHONE_17_PRO.height),
  list('phone', on, '手机 · 实验性 · 项目列表（信息茧房已开启）', IPHONE_17_PRO.height),
  page('phone', off, '手机 · 实验性 › 信息茧房 · 关闭（默认）', IPHONE_17_PRO.height),
  page('phone', on, '手机 · 实验性 › 信息茧房 · 打开：已找到、未找到、上次运行失败', IPHONE_17_PRO.height),
  list('desktop', on, '桌面 · 实验性 · 项目列表（信息茧房已开启）', 760),
  page('desktop', off, '桌面 · 实验性 › 信息茧房 · 关闭（默认）', 760),
  page('desktop', on, '桌面 · 实验性 › 信息茧房 · 打开：已找到、未找到、上次运行失败', 900),
  {
    ...page('desktop', on, '桌面 · 信息茧房 · 脚本文件名可打开编辑器', 900),
    name: 'desktop-script-hover',
    hover: '[data-hook="after_fetch.py"] button',
  },
  {
    ...page('desktop', withBlocks, '桌面 · 实验性 › 信息茧房 · 脚本卡片：最近一次拦下（有原因、无原因、同时失败、无记录）', 900),
    name: 'desktop-blocks',
  },
  {
    ...page('phone', withBlocks, '手机 · 实验性 › 信息茧房 · 脚本卡片：最近一次拦下（有原因、无原因、同时失败、无记录）', 1720),
    name: 'phone-blocks',
  },
]);

export default designFrames;
