// Shipped 找你 list frames: real AsksListMount + useAsks reading GET /api/inbox/envelopes from fixtures.api.
// Light theme only: board glass/live tokens currently define light values only (dark is a tracked gap).
import { AsksListMount } from '@/components/board';
import { InboxPage } from '@/components/workbench/InboxPage';
import type { EnvelopeRow } from '@/lib/board';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, mainBot, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, teamInbox } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { vaultApi, vaultFixtures } from '../vault/fixtures';
import { phoneShell } from '../workbench/fixtures';

const minsAgo = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const boardBots = [
  mainBot,
  bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];

const boardBotsEn = [
  mainBot,
  bot('pm', 'Product Manager', 'Backlog and priorities', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('cso', 'Security Lead', 'Weekly dependency and permission audits', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];

const row = (
  message_id: string,
  lane_bot_handle: string,
  subject: string,
  minutesAgo: number,
  extra: Partial<EnvelopeRow> = {},
): EnvelopeRow => ({
  message_id,
  session_id: `ses_${message_id}`,
  session_title: null,
  lane_bot_handle,
  bot_handle: extra.session_title ? null : lane_bot_handle,
  dispatched_by_session_id: null,
  dispatched_by_title: null,
  subject,
  expects: 'reply',
  when: 'whenever',
  created_at: minsAgo(minutesAgo),
  answered_at: null,
  buttons: [],
  chosen: null,
  ...extra,
});

const zhRows: EnvelopeRow[] = [
  // pm: all five groups
  row('pm_signing', 'pm', '安装包签名的密码改为保护档', 24 * 60, { when: 'blocked', session_title: '安装包签名' }),
  row('pm_weekly', 'pm', '每周用量报告上不上 2.5', 3 * 60, { when: 'today' }),
  row('pm_notes', 'pm', '2.4 的更新公告写哪几项', 24 * 60),
  row('pm_reindex', 'pm', '设置里加「单个项目手动重建索引」吗', 25 * 60, { buttons: ['做', '不做'] }),
  row('pm_rounds', 'pm', '文案和界面审读也加到两轮吗', 60, { buttons: ['留在一轮', '一起提到两轮'] }),
  row('pm_shots', 'pm', '商店页的截图用哪一组', 180, { session_title: '商店上架', buttons: ['浅色', '深色'] }),
  row('pm_backup', 'pm', '把签名文件另存一份离线备份', 24 * 60, { session_title: '安装包签名', buttons: ['做完了'] }),
  row('pm_built', 'pm', '2.5rc1 三个平台都已打包，升级测试通过', 20, { expects: 'read', session_title: '2.5rc1 安装包' }),
  row('pm_relnotes', 'pm', '2.5rc1 的发布说明这样发可以吗', 26 * 60, {
    when: 'today',
    session_title: '发布负责人',
    answered_at: minsAgo(14 * 60),
  }),
  // cso: used for interactive tap + clear states
  row('cso_rotate', 'cso', '密钥第三阶段轮换：给一个时段', 180, { when: 'blocked', session_title: '密钥轮换' }),
  row('cso_token', 'cso', '删掉那枚「旧部署」令牌', 24 * 60, { when: 'today', buttons: ['我已删', '先留着'] }),
  row('cso_wrapup', 'cso', '权限收尾：这次做哪几步', 48 * 60),
  row('cso_panel', 'cso', '代理机上的旧面板删不删', 5 * 60, { session_title: '代理机队', buttons: ['删除', '保留'] }),
  row('cso_freed', 'cso', '外置盘腾出 170 GB', 180, { expects: 'read', session_title: '磁盘巡检' }),
  row('cso_outage', 'cso', '每天 04:00 断网的原因找到了：规则更新，已改成每周一次', 360, { expects: 'read', session_title: '路由规则' }),
];

const enRows: EnvelopeRow[] = [
  row('pm_signing', 'pm', 'Move the signing password to Protected', 24 * 60, { when: 'blocked', session_title: 'Release signing' }),
  row('pm_weekly', 'pm', 'Weekly usage report: in 2.5 or not', 3 * 60, { when: 'today' }),
  row('pm_notes', 'pm', 'What the 2.4 announcement lists', 24 * 60),
  row('pm_reindex', 'pm', 'Add “rebuild one project’s index” to Settings?', 25 * 60, { buttons: ['Do it', 'Skip'] }),
  row('pm_rounds', 'pm', 'Two review rounds for copy and interface too?', 60, { buttons: ['Keep one', 'Two for all'] }),
  row('pm_shots', 'pm', 'Which screenshots for the store page', 180, { session_title: 'Store listing', buttons: ['Light', 'Dark'] }),
  row('pm_backup', 'pm', 'Keep an offline copy of the signing file', 24 * 60, { session_title: 'Release signing', buttons: ['Done'] }),
  row('pm_built', 'pm', '2.5rc1 is built for three platforms; the upgrade test passed', 20, { expects: 'read', session_title: '2.5rc1 installers' }),
  row('pm_relnotes', 'pm', 'Are the 2.5rc1 release notes fine to publish?', 26 * 60, {
    when: 'today',
    session_title: 'Release lead',
    answered_at: minsAgo(14 * 60),
  }),
];

const zhManyButtonsRows: EnvelopeRow[] = [
  row('pm_four', 'pm', '这次灰度发布先放哪几个平台', 45, {
    when: 'blocked',
    session_title: '发布负责人',
    buttons: ['macOS', 'Windows', 'iOS TestFlight', '全平台一起发'],
  }),
  row('pm_long', 'pm', '密钥轮换窗口要不要顺延到周一上午', 90, {
    when: 'today',
    session_title: '密钥轮换',
    buttons: ['按原计划今晚 22:00 切，不等周一', '顺延到周一'],
  }),
  row('pm_short', 'pm', '商店页的截图用哪一组', 180, {
    session_title: '商店上架',
    buttons: ['浅色', '深色'],
  }),
];

const enManyButtonsRows: EnvelopeRow[] = [
  row('pm_four', 'pm', 'Which platforms go into the first staged rollout', 45, {
    when: 'blocked',
    session_title: 'Release lead',
    buttons: ['macOS', 'Windows', 'iOS TestFlight', 'All platforms'],
  }),
  row('pm_long', 'pm', 'Move the key rotation window to Monday morning?', 90, {
    when: 'today',
    session_title: 'Key rotation',
    buttons: ['Keep tonight at 22:00 and do not wait for Monday', 'Move to Monday'],
  }),
  row('pm_short', 'pm', 'Which screenshots for the store page', 180, {
    session_title: 'Store listing',
    buttons: ['Light', 'Dark'],
  }),
];

function makeFixtures(rows: EnvelopeRow[], bots = boardBots): WorkbenchFixtures {
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com' },
    '/api/board': { enabled: false, bots: [], sessions: [] },
    '/api/inbox/envelopes': { enabled: true, rows, truncated: false },
    'POST /api/inbox/envelopes/cso_wrapup/dismiss': { ok: true },
    'POST /api/inbox/envelopes/cso_wrapup/reopen': { ok: true },
    'POST /api/sessions/ses_cso_panel/messages': { id: 'reply_1' },
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
  });
}

const desktopOver = (node: React.ReactNode) => () => (
  <div className="relative h-full">
    <DesktopScreen page={<InboxPage onOpenSearch={() => {}} />} />
    {node}
  </div>
);

const phoneOver = (node: React.ReactNode) => {
  const Phone = phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />);
  return () => (
    <div className="relative h-full overflow-hidden">
      <Phone />
      {node}
    </div>
  );
};

const base = { themes: ['light'] as ('light' | 'dark')[], route: '/inbox', status: 'shipped' as const };
const D = { ...base, width: 1440, height: 960 };
const P = { ...base, width: 390, height: 844 };

const designFrames: FrameSpec[] = frames([
  {
    ...D,
    name: 'desktop',
    title: '找你清单 · 桌面 · 一位伙伴的五段分组、按钮与已回行',
    fixtures: makeFixtures(zhRows),
    render: desktopOver(
      <AsksListMount botHandle="pm" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...P,
    name: 'phone',
    title: '找你清单 · 手机 · 底部弹层，分组名在行上方',
    fixtures: makeFixtures(zhRows),
    render: phoneOver(<AsksListMount botHandle="pm" enabled surface="sheet" />),
  },
  {
    ...D,
    name: 'desktop-cleared',
    title: '找你清单 · 桌面 · 点过按钮并清掉一条：行移入你回过，底部固定撤销行',
    fixtures: makeFixtures(zhRows),
    click: [
      '[data-ask-id="cso_panel"] button:has-text("删除")',
      '[data-ask-id="cso_wrapup"] button[aria-label="{t:live.asks.clear}"]',
    ],
    wait: 1100,
    render: desktopOver(
      <AsksListMount botHandle="cso" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...P,
    height: 920,
    name: 'phone-cleared',
    title: '找你清单 · 手机 · 点过按钮并清掉一条：撤销行固定在底部安全区上方',
    fixtures: makeFixtures(zhRows),
    click: [
      '[data-ask-id="cso_panel"] button:has-text("删除")',
      '[data-ask-id="cso_wrapup"] button[aria-label="{t:live.asks.clear}"]',
    ],
    wait: 1100,
    render: phoneOver(<AsksListMount botHandle="cso" enabled surface="sheet" />),
  },
  {
    ...D,
    name: 'desktop-empty',
    title: '找你清单 · 桌面 · 没有事找你',
    fixtures: makeFixtures([]),
    render: desktopOver(
      <AsksListMount botHandle="pm" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...D,
    name: 'desktop-many-buttons',
    title: '找你清单 · 桌面 · 超过两个按钮或长标签时自动落到标题下方',
    fixtures: makeFixtures(zhManyButtonsRows),
    render: desktopOver(
      <AsksListMount botHandle="pm" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...D,
    name: 'desktop-en',
    title: '找你清单 · 桌面 · 英文版式',
    fixtures: makeFixtures(enRows, boardBotsEn),
    render: desktopOver(
      <AsksListMount botHandle="pm" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...D,
    name: 'desktop-many-buttons-en',
    title: '找你清单 · 桌面 · 英文多按钮与长标签落行',
    fixtures: makeFixtures(enManyButtonsRows, boardBotsEn),
    render: desktopOver(
      <AsksListMount botHandle="pm" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...P,
    name: 'phone-en',
    title: '找你清单 · 手机 · 英文版式',
    fixtures: makeFixtures(enRows, boardBotsEn),
    render: phoneOver(<AsksListMount botHandle="pm" enabled surface="sheet" />),
  },
]);

export default designFrames;
