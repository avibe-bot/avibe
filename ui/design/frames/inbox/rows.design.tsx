// The shipped Inbox (variant 2): calm two-line conversation rows, two-word Unread / All tablist,
// bell and Mark all read with Undo on one row above the list, and the sidebar hover popover.
// Each frame uses only the shipped components and the design cast:
//   two              phone, Unread, nothing waiting on the reader
//   two-all          phone, All, all fourteen conversations
//   two-approval     phone, a Vault request waiting on top
//   two-clear        phone, nothing unread: Unread stays open and says so
//   two-loading      phone, first load skeleton
//   two-muted        phone, Session notifications muted
//   two-bell         phone, notification bell opened
//   two-marked       phone, Mark all read tapped on Unread, with Undo toast
//   two-all-marked   phone, Mark all read tapped on All, with Undo toast
//   two-many         375 px phone, 99+ unread, Session notifications muted
//   two-desk         desktop page, All
//   two-desk-hover   desktop page, mouse hovering an unread row
//   two-peek         desktop sidebar hover popover
import { Route, Routes } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { InboxPage } from '@/components/workbench/InboxPage';
import type { InboxSession } from '@/context/ApiContext';
import { VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS } from '@/lib/vaultPendingRequests';

import { frames, type FrameSpec } from '../../frame';
import { demoBots, demoProjects, inboxRow, type WorkbenchFixtures } from '../../shell/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { accessRequest, vaultApi } from '../vault/fixtures';
import { consolePage, workbenchFixtures } from '../workbench/fixtures';
import { PeekFrame } from './rowsHelpers';

const asked = typeof window === 'undefined' ? new URLSearchParams() : new URLSearchParams(window.location.search);
const isEn = asked.get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const HOUR = 60;
const DAY = 24 * HOUR;

interface Seed {
  row: InboxSession;
  unread: number;
}
const seed = (
  id: string,
  project: string | null,
  title: string,
  said: string,
  minutes: number,
  unread = 0,
  who: Pick<InboxSession, 'partner' | 'agent_backend' | 'summary'> = {},
): Seed => ({ unread, row: inboxRow(id, project, title, said, minutes, unread, who) });

// Fourteen made-up conversations covering every row shape: partners' main chats, partners' topics
// in and outside a Project, ordinary Sessions in and outside one, 99+, a 30-char title, a URL,
// an image summary, a list answer, just now and three weeks ago.
const seeds: Seed[] = [
  seed(
    'ses_pm',
    null,
    '',
    pick('好，记下了。三版明早给你，都用真实的套餐数据，不放占位的数字。', 'Noted. Three versions by tomorrow morning, all on the real plan data, no placeholder numbers.'),
    0,
    1,
    { summary: { text: pick('好，记下了', 'Noted') } },
  ),
  seed(
    'ses_in_refunds',
    null,
    pick('把上个季度每个渠道的退款原因按周汇总成一张表，周五前给财务看', 'Sum up last quarter’s refund reasons by channel and week in one table for finance by Friday'),
    pick('按周汇总好了，一共十三周、五个渠道；退款最多的是应用商店，占了四成，原因里排第一的是重复扣费。', 'Summed up by week: thirteen weeks, five channels; most refunds come from the app store, four in ten, and double charging leads the reasons.'),
    4,
    3,
    {
      partner: 'cso',
      agent_backend: 'vibey',
      summary: { text: pick('按周汇总好了，一共十三周…', 'Summed up by week…') },
    },
  ),
  seed(
    'ses_in_pr',
    'avibe',
    pick('PR #3073 交付', 'Deliver PR #3073'),
    pick('CI 失败：`unit-tests (2/8)`，是 flaky 的 SQLite 锁超时，已经重跑。', 'CI failed: `unit-tests (2/8)`, a flaky SQLite lock timeout; rerun started.'),
    12,
    2,
    {
      agent_backend: 'codex',
      summary: { text: pick('CI 失败：unit-tests (2/8)…', 'CI failed: unit-tests (2/8)…') },
    },
  ),
  seed(
    'ses_cso',
    null,
    '',
    pick('avault 依赖里发现 2 个高危漏洞，**升级到 0.7.0** 可以修复，要我开 PR 吗？', 'Found 2 high-severity issues in avault’s dependencies; **upgrading to 0.7.0** fixes both. Shall I open a PR?'),
    26,
    128,
    {
      summary: { text: pick('avault 依赖里发现 2 个高危漏洞…', 'Found 2 high-severity issues…') },
    },
  ),
  seed(
    'ses_in_release',
    null,
    pick('周五的发布检查', 'Friday’s release check'),
    pick('清单过了一遍，只差桌面端的签名。其余六项我已经标成完成，签名要等证书下来。', 'Went through the list; only the Desktop signature is missing. The other six are marked done, the signature waits for the certificate.'),
    52,
    0,
    {
      partner: 'main',
      agent_backend: 'vibey',
      summary: { text: pick('清单过了一遍，只差桌面端的签名', 'Went through the list…') },
    },
  ),
  seed(
    'ses_in_audit',
    'chainbot',
    pick('合约审计', 'Contract audit'),
    pick('三个函数的权限检查已补齐，测试全绿。', 'Permission checks added to three functions; tests are green.'),
    95,
    1,
    {
      partner: 'cso',
      agent_backend: 'vibey',
      summary: { text: pick('三个函数的权限检查已补齐…', 'Permission checks added…') },
    },
  ),
  seed(
    'ses_in_weekly',
    null,
    pick('周报草稿', 'Memo'),
    'https://docs.example.com/team/weekly/2026-w51/draft?view=full',
    3 * HOUR,
    0,
    {
      agent_backend: 'vibey',
      summary: { text: 'docs.example.com/…' },
    },
  ),
  seed(
    'ses_main',
    null,
    '',
    pick('要现在就发给财务吗？表在附件里。', 'Shall I send it to finance now? The table is attached.'),
    4 * HOUR,
    0,
    { summary: { text: pick('要现在就发给财务吗？', 'Shall I send it to finance now?') } },
  ),
  seed(
    'ses_in_inbox',
    'avibe',
    pick('收件箱分类设计', 'Inbox sections'),
    pick('伙伴排第一组，其余按项目分；置顶的排在各组最前。', 'Partners first, the rest by project; pinned ones lead each group.'),
    5 * HOUR,
    0,
    {
      agent_backend: 'claude',
      summary: { text: pick('伙伴排第一组，其余按项目分…', 'Partners first, the rest…') },
    },
  ),
  seed(
    'ses_in_onboarding',
    null,
    pick('新手引导太长', 'Onboarding is too long'),
    pick('![新手引导第二步](https://files.example.com/onboarding/step-2.png)', '![Onboarding, step two](https://files.example.com/onboarding/step-2.png)'),
    DAY + 2 * HOUR,
    0,
    {
      partner: 'pm',
      agent_backend: 'vibey',
      summary: { text: pick('新手引导第二步', 'Onboarding, step two'), kind: 'image' },
    },
  ),
  seed(
    'ses_in_docs',
    'avibe-docs',
    pick('中英文档校对', 'Docs: Chinese against English'),
    pick('发现 3 处中英文不对应：\n- 安装页的端口号\n- 配对步骤的顺序\n- 保险库的名称', 'Three places where the two languages differ:\n- the port on the install page\n- the order of the pairing steps\n- the Vault’s name'),
    2 * DAY,
    0,
    {
      agent_backend: 'claude',
      summary: { text: pick('发现 3 处中英文不对应', 'Three places where the two…') },
    },
  ),
  seed(
    'ses_in_voice',
    'avibe',
    pick('语音输入的延迟', 'Voice input latency'),
    pick('首字延迟从 900 毫秒降到 380。冷启动还没测。', 'First-word delay is down from 900 ms to 380 ms. Cold start is not measured yet.'),
    2 * DAY + 3 * HOUR,
    0,
    {
      agent_backend: 'vibey',
      summary: { text: pick('首字延迟从 900 毫秒降到 380', 'First-word delay is down…') },
    },
  ),
  seed(
    'ses_in_backups',
    null,
    pick('备份放哪', 'Where backups go'),
    pick('先放本机和一块外置盘。', 'On this Mac and one external disk for now.'),
    3 * DAY,
    0,
    {
      partner: 'main',
      agent_backend: 'vibey',
      summary: { text: pick('先放本机和一块外置盘', 'On this Mac and one external…') },
    },
  ),
  seed(
    'ses_in_logs',
    null,
    pick('谁能读生产日志', 'Who can read production logs'),
    pick('现在是四个人，我建议收到两个。名单我放在话题里了。', 'Four people today; I suggest two. The list is in the topic.'),
    21 * DAY,
    0,
    {
      agent_backend: 'codex',
      summary: { text: pick('现在是四个人，我建议收到两个', 'Four people today; I suggest two') },
    },
  ),
];

const rows = seeds.map((each) => each.row);
const unread = Object.fromEntries(seeds.filter((each) => each.unread > 0).map((each) => [each.row.session_id, each.unread]));
const config = { '/api/config': { ...settingsConfig, language: undefined } };
const shell: WorkbenchFixtures = { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true, inboxSessions: rows, unreadBySession: unread };
const allTab = { 'vibe-remote:inbox-filter': JSON.stringify({ tab: 'all' }) };

const plain = workbenchFixtures(config, shell);
const everything = workbenchFixtures(config, { ...shell, storage: allTab });
const many = workbenchFixtures(config, {
  ...shell,
  unreadBySession: {
    ...unread,
    ...Object.fromEntries(Array.from({ length: 105 }, (_, at) => [`ses_far_${at}`, 1])),
  },
});
const clear = workbenchFixtures(config, {
  ...shell,
  inboxSessions: rows.map((row) => ({ ...row, unread: false, unread_count: 0 })),
  unreadBySession: {},
});
const loading = workbenchFixtures(config, { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true, inboxLoading: true });
const approval = workbenchFixtures(
  { ...vaultApi({ grants: [], requests: [accessRequest] }), ...config, '/api/vault/requests/vrq_access': { ok: true, request: accessRequest } },
  { ...shell, storage: { [VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox]: JSON.stringify({ state: 'open' }) } },
);

const phoneApp = (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
    </Route>
  </Routes>
);
const desk = consolePage(<InboxPage onOpenSearch={() => {}} />);

const phone = (
  name: string,
  title: string,
  fixtures: WorkbenchFixtures,
  extra: Partial<FrameSpec> = {},
  muted = false,
): FrameSpec => ({
  name,
  title,
  width: 390,
  height: 844,
  status: 'shipped',
  route: '/inbox',
  fixtures: muted ? { ...fixtures, notificationPreferences: { sessions: false } } : fixtures,
  render: () => phoneApp,
  ...extra,
});

const designFrames = frames([
  phone('two', '收件箱 · 手机 · 未读', plain),
  phone('two-all', '收件箱 · 手机 · 全部', everything, { height: 1180 }),
  phone('two-approval', '收件箱 · 手机 · 有一个请求在等', approval),
  phone('two-clear', '收件箱 · 手机 · 没有未读的', clear),
  phone('two-loading', '收件箱 · 手机 · 第一次加载', loading, { themes: ['light'] }),
  phone('two-muted', '收件箱 · 手机 · 普通会话的通知关了', plain, { themes: ['light'] }, true),
  phone('two-bell', '收件箱 · 手机 · 点开铃铛', plain, { click: ['[data-inbox-bell]'] }),
  phone('two-marked', '收件箱 · 手机 · 未读里点了「全部已读」，可撤销', plain, { click: ['[data-inbox-markall]'] }),
  phone('two-all-marked', '收件箱 · 手机 · 全部里点了「全部已读」，可撤销', everything, { click: ['[data-inbox-markall]'], themes: ['light'] }),
  phone('two-many', '收件箱 · 最窄的手机 · 99+ 未读且普通会话通知关闭', many, { width: 375, themes: ['light'] }, true),
  {
    name: 'two-desk',
    title: '收件箱 · 桌面 · 全部',
    width: 1192,
    height: 1100,
    status: 'shipped',
    route: '/inbox',
    fixtures: everything,
    render: desk,
  },
  {
    name: 'two-desk-hover',
    title: '收件箱 · 桌面 · 鼠标停在一条未读上',
    width: 1192,
    height: 700,
    status: 'shipped',
    themes: ['light'],
    route: '/inbox',
    fixtures: everything,
    hover: '[data-inbox-session-id="ses_in_refunds"]',
    render: desk,
  },
  {
    name: 'two-desk-hover-read',
    title: '收件箱 · 桌面 · 鼠标停在一条已读上',
    width: 1192,
    height: 700,
    status: 'shipped',
    route: '/inbox',
    fixtures: everything,
    hover: '[data-inbox-session-id="ses_in_inbox"]',
    render: desk,
  },
  phone('two-swipe-unread', '收件箱 · 手机 · 已读行左滑标为未读 · 未过 30%', everything, {
    height: 844,
    render: () => (
      <>
        {phoneApp}
        <style>{`
          [data-flip-id="ses_in_inbox"] > div:has(> article) { transform: translateX(-84px); }
          [data-flip-id="ses_in_inbox"] [data-swipe-side="end"] { transform: translateX(calc(100% - 84px)); }
        `}</style>
      </>
    ),
  }),
  phone('two-swipe-unread-armed', '收件箱 · 手机 · 已读行左滑标为未读 · 已过 30%', everything, {
    height: 844,
    render: () => (
      <>
        {phoneApp}
        <style>{`
          [data-flip-id="ses_in_inbox"] > div:has(> article) { transform: translateX(-144px); }
          [data-flip-id="ses_in_inbox"] [data-swipe-side="end"] { transform: translateX(calc(100% - 144px)); }
          [data-flip-id="ses_in_inbox"] .swipe-action { --swipe-armed: 1; }
        `}</style>
      </>
    ),
  }),
  {
    name: 'two-peek',
    title: '收件箱 · 桌面 · 侧栏旁的浮层',
    width: 420,
    height: 520,
    status: 'shipped',
    themes: ['light'],
    fixtures: plain,
    render: () => <PeekFrame />,
  },
]);

export default designFrames;
