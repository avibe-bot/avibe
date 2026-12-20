// Shipped 现场 closed summary frames (form 新 1; ui/design: board/glance-shipped/*).
// Renders real InboxPage + GlanceMount + useBoard + useAsks backed by fixtures.api
// (`GET /api/board` and `GET /api/inbox/envelopes`) with `sessionWhiteboard: true`.
// Foot handle (展开) is intentionally absent until PR C adds board expansion.
// Light theme only: `live` tokens currently define light values only (plan §12).
import { GlanceMount } from '@/components/board';
import { InboxPage } from '@/components/workbench/InboxPage';
import type { BoardBot, BoardPhase, BoardSession, EnvelopeRow } from '@/lib/board';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, mainBot, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, teamInbox } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { vaultApi, vaultFixtures } from '../vault/fixtures';
import { phoneShell } from '../workbench/fixtures';

const minsAgo = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const zhBots = [
  mainBot,
  bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];

const enBots = [
  mainBot,
  bot('pm', 'Product Manager', 'Backlog and priorities', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('cso', 'Security Lead', 'Weekly dependency and permission audits', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];

const boardBotsZh: BoardBot[] = [
  { handle: 'pm', name: '产品经理', sentence: '2.4 已发布；在带 2.5 和新手引导' },
  { handle: 'cso', name: '首席安全官', sentence: '依赖、权限和密钥的收尾' },
];

const boardBotsEn: BoardBot[] = [
  { handle: 'pm', name: 'Product Manager', sentence: '2.4 is out; running 2.5 and onboarding' },
  { handle: 'cso', name: 'Security Lead', sentence: 'Wrapping up dependencies, permissions and keys' },
];

function sess(
  session_id: string,
  lane_bot_handle: string,
  state: BoardPhase,
  blocked = false,
): BoardSession {
  return {
    session_id,
    title: session_id,
    lane_bot_handle,
    dispatched_by_title: null,
    state,
    state_source: 'system',
    state_at: minsAgo(15),
    line: null,
    waits_on: null,
    blocked,
  };
}

const BUSY_SESSIONS: BoardSession[] = [
  // pm: 4 go, 10 wait (signing blocked), 9 done
  sess('signing', 'pm', 'wait', true),
  sess('search', 'pm', 'go'),
  sess('onboard', 'pm', 'go'),
  sess('release', 'pm', 'go'),
  sess('designer', 'pm', 'go'),
  sess('sync', 'pm', 'wait'),
  sess('rc', 'pm', 'wait'),
  sess('import', 'pm', 'wait'),
  sess('login', 'pm', 'wait'),
  sess('store', 'pm', 'wait'),
  sess('mail', 'pm', 'wait'),
  sess('perf', 'pm', 'wait'),
  sess('merge', 'pm', 'wait'),
  sess('docs', 'pm', 'wait'),
  sess('export', 'pm', 'done'),
  sess('trial', 'pm', 'done'),
  sess('reads', 'pm', 'done'),
  sess('teammate', 'pm', 'done'),
  sess('history', 'pm', 'done'),
  sess('image', 'pm', 'done'),
  sess('qa', 'pm', 'done'),
  sess('drafts', 'pm', 'done'),
  sess('crash', 'pm', 'done'),
  // cso: 1 stuck, 1 go, 7 wait (rotate blocked), 4 done
  sess('rotate', 'cso', 'wait', true),
  sess('drill', 'cso', 'stuck'),
  sess('verify', 'cso', 'go'),
  sess('runner', 'cso', 'wait'),
  sess('cert', 'cso', 'wait'),
  sess('monitor', 'cso', 'wait'),
  sess('ci', 'cso', 'wait'),
  sess('deps', 'cso', 'wait'),
  sess('fleet', 'cso', 'wait'),
  sess('disk', 'cso', 'done'),
  sess('gate', 'cso', 'done'),
  sess('route', 'cso', 'done'),
  sess('secread', 'cso', 'done'),
];

const toWorking = (ids: readonly string[]): BoardSession[] =>
  BUSY_SESSIONS.map((s) =>
    ids.includes(s.session_id) ? { ...s, state: 'go', blocked: false } : s,
  );

const NORMAL_SESSIONS = toWorking([
  'rotate',
  'drill',
  'export',
  'trial',
  'reads',
  'teammate',
  'history',
  'gate',
  'route',
]);

const QUIET_SESSIONS = toWorking(['signing', 'rotate', 'drill']);

function askRow(
  message_id: string,
  lane_bot_handle: string,
  subject: string,
  minutesAgo: number,
  extra: Partial<EnvelopeRow> = {},
): EnvelopeRow {
  return {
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
  };
}

const BUSY_ASKS_ZH: EnvelopeRow[] = [
  // pm: 9 reply + 1 read + 1 answered
  askRow('signing', 'pm', '安装包签名的密码改为保护档', 24 * 60, { when: 'blocked', session_title: '安装包签名' }),
  askRow('weekly', 'pm', '每周用量报告上不上 2.5', 180, { when: 'today' }),
  askRow('notes', 'pm', '2.4 的更新公告写哪几项', 24 * 60),
  askRow('reindex', 'pm', '设置里加「单个项目手动重建索引」吗', 25 * 60, { buttons: ['做', '不做'] }),
  askRow('rounds', 'pm', '文案和界面审读也加到两轮吗', 60, { buttons: ['留在一轮', '一起提到两轮'] }),
  askRow('shots', 'pm', '商店页的截图用哪一组', 180, { session_title: '商店上架', buttons: ['浅色', '深色'] }),
  askRow('backup', 'pm', '把签名文件另存一份离线备份', 24 * 60, { session_title: '安装包签名', buttons: ['做完了'] }),
  askRow('extkey', 'pm', '把扩展的备用密钥存进密码管理器', 25 * 60, { buttons: ['做完了'] }),
  askRow('reset', 'pm', '另一台电脑上做一次 Passkey 重置', 72 * 60, { buttons: ['做完了'] }),
  askRow('built', 'pm', '2.5rc1 三个平台都已打包，升级测试通过', 20, { expects: 'read', session_title: '2.5rc1 安装包' }),
  askRow('relnotes', 'pm', '2.5rc1 的发布说明这样发可以吗', 26 * 60, { when: 'today', session_title: '发布负责人', answered_at: minsAgo(14 * 60) }),
  // cso: 6 reply + 2 read
  askRow('rotate', 'cso', '密钥第三阶段轮换：给一个时段', 180, { when: 'blocked', session_title: '密钥轮换' }),
  askRow('token', 'cso', '删掉那枚「旧部署」令牌', 24 * 60, { when: 'today', buttons: ['我已删', '先留着'] }),
  askRow('wrapup', 'cso', '权限收尾：这次做哪几步', 48 * 60),
  askRow('panel', 'cso', '代理机上的旧面板删不删', 300, { session_title: '代理机队', buttons: ['删除', '保留'] }),
  askRow('storekey', 'cso', '给商店签名密钥换新', 24 * 60, { buttons: ['现在换', '过审后再换'] }),
  askRow('update', 'cso', '挑个时间装系统更新（约 15 GB，要重启）', 180, { session_title: '磁盘巡检' }),
  askRow('freed', 'cso', '外置盘腾出 170 GB', 180, { expects: 'read', session_title: '磁盘巡检' }),
  askRow('outage', 'cso', '每天 04:00 断网的原因找到了：规则更新，已改成每周一次', 360, { expects: 'read', session_title: '路由规则' }),
];

const NORMAL_ASK_IDS = new Set(['signing', 'weekly', 'notes', 'wrapup', 'outage']);
const NORMAL_ASKS_ZH = BUSY_ASKS_ZH.filter((row) => NORMAL_ASK_IDS.has(row.message_id));

const BUSY_ASKS_EN: EnvelopeRow[] = [
  // pm: 9 reply + 1 read + 1 answered
  askRow('signing', 'pm', 'Move the signing password to Protected', 24 * 60, { when: 'blocked', session_title: 'Release signing' }),
  askRow('weekly', 'pm', 'Weekly usage report: in 2.5 or not', 180, { when: 'today' }),
  askRow('notes', 'pm', 'What the 2.4 announcement lists', 24 * 60),
  askRow('reindex', 'pm', 'Add “rebuild one project’s index” to Settings?', 25 * 60, { buttons: ['Do it', 'Skip'] }),
  askRow('rounds', 'pm', 'Two review rounds for copy and interface too?', 60, { buttons: ['Keep one', 'Two for all'] }),
  askRow('shots', 'pm', 'Which screenshots for the store page', 180, { session_title: 'Store listing', buttons: ['Light', 'Dark'] }),
  askRow('backup', 'pm', 'Keep an offline copy of the signing file', 24 * 60, { session_title: 'Release signing', buttons: ['Done'] }),
  askRow('extkey', 'pm', 'Store the extension’s standby key in the password manager', 25 * 60, { buttons: ['Done'] }),
  askRow('reset', 'pm', 'Reset the Passkey on the other computer', 72 * 60, { buttons: ['Done'] }),
  askRow('built', 'pm', '2.5rc1 is built for three platforms; the upgrade test passed', 20, { expects: 'read', session_title: '2.5rc1 installers' }),
  askRow('relnotes', 'pm', 'Are the 2.5rc1 release notes fine to publish?', 26 * 60, { when: 'today', session_title: 'Release lead', answered_at: minsAgo(14 * 60) }),
  // cso: 6 reply + 2 read
  askRow('rotate', 'cso', 'Key rotation, phase 3: name a slot', 180, { when: 'blocked', session_title: 'Key rotation' }),
  askRow('token', 'cso', 'Delete the “old deploy” token', 24 * 60, { when: 'today', buttons: ['Deleted', 'Keep it'] }),
  askRow('wrapup', 'cso', 'Permissions wrap-up: which steps this time', 48 * 60),
  askRow('panel', 'cso', 'Remove the old panel on the proxy host?', 300, { session_title: 'Proxy fleet', buttons: ['Remove', 'Keep'] }),
  askRow('storekey', 'cso', 'Renew the store signing key', 24 * 60, { buttons: ['Now', 'After review'] }),
  askRow('update', 'cso', 'Pick a time for the system update (15 GB, needs a restart)', 180, { session_title: 'Disk patrol' }),
  askRow('freed', 'cso', 'Freed 170 GB on the external drive', 180, { expects: 'read', session_title: 'Disk patrol' }),
  askRow('outage', 'cso', 'Found the daily 04:00 outage: rule updates, now weekly', 360, { expects: 'read', session_title: 'Routing rules' }),
];

function makeFixtures(
  bots: BoardBot[],
  sessions: BoardSession[],
  rows: EnvelopeRow[],
  roster = zhBots,
): WorkbenchFixtures {
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
    '/api/board': { enabled: true, bots, sessions },
    '/api/inbox/envelopes': { enabled: true, rows, truncated: false },
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots: roster,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
  });
}

const desktopInbox = () => <DesktopScreen page={<InboxPage onOpenSearch={() => {}} />} />;
const PhoneInbox = phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />);
const phoneInbox = () => <PhoneInbox />;
const alone = (widthClass: string, phone: boolean) => () => (
  <div className={`page-glow-console h-full ${widthClass}`}>
    <GlanceMount phone={phone} still className={phone ? undefined : 'mx-auto max-w-4xl'} />
  </div>
);

const base = {
  themes: ['light'] as ('light' | 'dark')[],
  route: '/inbox',
  status: 'shipped' as const,
  reducedMotion: true,
};
const D = { ...base, width: 1440, height: 900 };
const P = { ...base, width: 390, height: 844 };

const designFrames: FrameSpec[] = frames([
  {
    ...D,
    name: 'desktop',
    title: '摘要（实装）· 桌面 · 忙的一天：每位伙伴一行（那一句话、一排点），下面是它找你的两件和「还有 N 件」（无展开把手）',
    fixtures: makeFixtures(boardBotsZh, BUSY_SESSIONS, BUSY_ASKS_ZH),
    render: desktopInbox,
  },
  {
    ...P,
    name: 'phone',
    title: '摘要（实装）· 手机 · 忙的一天：位于搜索栏上方，名字、那一句话、一排点，然后两件和「还有 N 件」',
    fixtures: makeFixtures(boardBotsZh, BUSY_SESSIONS, BUSY_ASKS_ZH),
    render: phoneInbox,
  },
  {
    ...D,
    name: 'desktop-normal',
    title: '摘要（实装）· 桌面 · 平常的一天：一位伙伴三件（含停着等），另一位一件不急加一条看一眼',
    fixtures: makeFixtures(boardBotsZh, NORMAL_SESSIONS, NORMAL_ASKS_ZH),
    render: desktopInbox,
  },
  {
    ...P,
    name: 'phone-normal',
    title: '摘要（实装）· 手机 · 平常的一天',
    fixtures: makeFixtures(boardBotsZh, NORMAL_SESSIONS, NORMAL_ASKS_ZH),
    render: phoneInbox,
  },
  {
    ...D,
    name: 'desktop-quiet',
    title: '摘要（实装）· 桌面 · 没有事找你：顶上说一句，一行字都没有',
    fixtures: makeFixtures(boardBotsZh, QUIET_SESSIONS, []),
    render: desktopInbox,
  },
  {
    ...P,
    name: 'phone-quiet',
    title: '摘要（实装）· 手机 · 没有事找你',
    fixtures: makeFixtures(boardBotsZh, QUIET_SESSIONS, []),
    render: phoneInbox,
  },
  {
    ...D,
    height: 620,
    name: 'desktop-en',
    title: '摘要（实装）· 桌面 · 英文版式',
    fixtures: makeFixtures(boardBotsEn, BUSY_SESSIONS, BUSY_ASKS_EN, enBots),
    render: alone('px-12 py-10', false),
  },
  {
    ...P,
    name: 'phone-en',
    title: '摘要（实装）· 手机 · 英文版式',
    fixtures: makeFixtures(boardBotsEn, BUSY_SESSIONS, BUSY_ASKS_EN, enBots),
    render: alone('px-3.5 py-4', true),
  },
  {
    ...D,
    width: 840,
    name: 'desktop-md',
    title: '摘要（实装）· 窄桌面（840px 带侧栏）：名字不压扁，点行顺到下一行',
    fixtures: makeFixtures(boardBotsZh, BUSY_SESSIONS, BUSY_ASKS_ZH),
    render: desktopInbox,
  },
  {
    ...D,
    reducedMotion: false,
    name: 'desktop-pulse',
    title: '摘要（实装）· 桌面 · 推进中圆点呼吸动效运行态（用于采样透明度）',
    fixtures: makeFixtures(boardBotsZh, BUSY_SESSIONS, BUSY_ASKS_ZH),
    render: desktopInbox,
  },
]);

export default designFrames;
