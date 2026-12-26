// The whole Inbox, three ways: the shipped page (`today`), the row of the topic list as Product described
// it (`one`), and the designer's (`two`). `try` is the page to hold in the hand, under a strip that
// switches between the three; the others hold one way and one case each for a picture:
//   <way>            the phone, 未读, nothing waiting on the reader (what the counts are taken on);
//   <way>-all        the phone, 全部, every one of the fourteen conversations;
//   <way>-approval   a Vault request waits on top;
//   <way>-clear      nothing unread (`two-clear-unread`: he then taps 未读);
//   <way>-loading    the first load;
//   <way>-muted      the notifications of ordinary conversations are off;
//   one-menu         what stands behind 1's ⋯;
//   two-bell         2: the bell opened, the shipped switches under it;
//   two-marked       2: 全部已读 tapped on 未读, with 「撤销」 (`two-all-marked`: on 全部);
//   two-many         2: the row over the list at its worst: 99+ unread, a muted kind, the narrowest phone;
//   <way>-desk       the desktop page (`-desk-hover`: a mouse over an unread row);
//   <way>-peek       the desktop's hover list beside the sidebar.
// The owner asked (12-26) for the green word AGENT to go and for the whole layout to be looked at; of 2
// he said at 20:56 that 通知 and 全部已读 must not hide behind ⋯: they stand in the row over the list.
// The fourteen conversations hold every kind: three partners' main chats, partners' topics in and outside
// a Project, ordinary Sessions in and outside one, 99+, a title of thirty characters, an address, a
// picture, an answer that is a list, just now and three weeks ago.
import { Route, Routes } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { Popover, PopoverAnchor } from '@/components/ui/popover';
import type { InboxSession } from '@/context/ApiContext';
import { VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS } from '@/lib/vaultPendingRequests';

import { frames, type FrameSpec } from '../../frame';
import { InboxLab, InboxLabPage, InboxLabPeek, InboxLabReading, type InboxVariant, INBOX_VARIANTS, isInboxVariant } from '../../kit/inbox-rows-lab';
import { demoBots, demoProjects, inboxRow, type WorkbenchFixtures } from '../../shell/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { accessRequest, vaultApi } from '../vault/fixtures';
import { consolePage, workbenchFixtures } from '../workbench/fixtures';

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
  who: Pick<InboxSession, 'partner' | 'agent_backend'> = {},
): Seed => ({ unread, row: inboxRow(id, project, title, said, minutes, unread, who) });

// The newest first, as the feed serves them.
const seeds: Seed[] = [
  // A partner's main chat reads as the partner.
  seed('ses_pm', null, '', pick('好，记下了。三版明早给你，都用真实的套餐数据，不放占位的数字。', 'Noted. Three versions by tomorrow morning, all on the real plan data, no placeholder numbers.'), 0, 1),
  // A partner's topic in no Project, with a title of thirty characters.
  seed('ses_in_refunds', null, pick('把上个季度每个渠道的退款原因按周汇总成一张表，周五前给财务看', 'Sum up last quarter’s refund reasons by channel and week in one table for finance by Friday'),
    pick('按周汇总好了，一共十三周、五个渠道；退款最多的是应用商店，占了四成，原因里排第一的是重复扣费。', 'Summed up by week: thirteen weeks, five channels; most refunds come from the app store, four in ten, and double charging leads the reasons.'),
    4, 3, { partner: 'cso', agent_backend: 'vibey' }),
  // An ordinary Session in a Project.
  seed('ses_in_pr', 'avibe', pick('PR #3073 交付', 'Deliver PR #3073'),
    pick('CI 失败：`unit-tests (2/8)`，是 flaky 的 SQLite 锁超时，已经重跑。', 'CI failed: `unit-tests (2/8)`, a flaky SQLite lock timeout; rerun started.'), 12, 2, { agent_backend: 'codex' }),
  seed('ses_cso', null, '', pick('avault 依赖里发现 2 个高危漏洞，**升级到 0.7.0** 可以修复，要我开 PR 吗？', 'Found 2 high-severity issues in avault’s dependencies; **upgrading to 0.7.0** fixes both. Shall I open a PR?'), 26, 128),
  seed('ses_in_release', null, pick('周五的发布检查', 'Friday’s release check'),
    pick('清单过了一遍，只差桌面端的签名。其余六项我已经标成完成，签名要等证书下来。', 'Went through the list; only the Desktop signature is missing. The other six are marked done, the signature waits for the certificate.'),
    52, 0, { partner: 'main', agent_backend: 'vibey' }),
  // A partner's topic in a Project.
  seed('ses_in_audit', 'chainbot', pick('合约审计', 'Contract audit'), pick('三个函数的权限检查已补齐，测试全绿。', 'Permission checks added to three functions; tests are green.'), 95, 1, { partner: 'cso', agent_backend: 'vibey' }),
  // An ordinary Session in no Project, whose answer is an address.
  seed('ses_in_weekly', null, pick('周报草稿', 'Memo'), 'https://docs.example.com/team/weekly/2026-w51/draft?view=full', 3 * HOUR, 0, { agent_backend: 'vibey' }),
  seed('ses_main', null, '', pick('要现在就发给财务吗？表在附件里。', 'Shall I send it to finance now? The table is attached.'), 4 * HOUR),
  seed('ses_in_inbox', 'avibe', pick('收件箱分类设计', 'Inbox sections'),
    pick('伙伴排第一组，其余按项目分；置顶的排在各组最前。', 'Partners first, the rest by project; pinned ones lead each group.'), 5 * HOUR, 0, { agent_backend: 'claude' }),
  // An answer that is a picture.
  seed('ses_in_onboarding', null, pick('新手引导太长', 'Onboarding is too long'),
    pick('![新手引导第二步](https://files.example.com/onboarding/step-2.png)', '![Onboarding, step two](https://files.example.com/onboarding/step-2.png)'), DAY + 2 * HOUR, 0, { partner: 'pm', agent_backend: 'vibey' }),
  // An answer that is a list.
  seed('ses_in_docs', 'avibe-docs', pick('中英文档校对', 'Docs: Chinese against English'),
    pick('发现 3 处中英文不对应：\n- 安装页的端口号\n- 配对步骤的顺序\n- 保险库的名称', 'Three places where the two languages differ:\n- the port on the install page\n- the order of the pairing steps\n- the Vault’s name'),
    2 * DAY, 0, { agent_backend: 'claude' }),
  seed('ses_in_voice', 'avibe', pick('语音输入的延迟', 'Voice input latency'),
    pick('首字延迟从 900 毫秒降到 380。冷启动还没测。', 'First-word delay is down from 900 ms to 380 ms. Cold start is not measured yet.'), 2 * DAY + 3 * HOUR, 0, { agent_backend: 'vibey' }),
  seed('ses_in_backups', null, pick('备份放哪', 'Where backups go'), pick('先放本机和一块外置盘。', 'On this Mac and one external disk for now.'), 3 * DAY, 0, { partner: 'main', agent_backend: 'vibey' }),
  seed('ses_in_logs', null, pick('谁能读生产日志', 'Who can read production logs'),
    pick('现在是四个人，我建议收到两个。名单我放在话题里了。', 'Four people today; I suggest two. The list is in the topic.'), 21 * DAY, 0, { agent_backend: 'codex' }),
];

const rows = seeds.map((each) => each.row);
const unread = Object.fromEntries(seeds.filter((each) => each.unread > 0).map((each) => [each.row.session_id, each.unread]));
const config = { '/api/config': { ...settingsConfig, language: undefined } };
// The one list of topics is on (`topic_list`), so a topic in no Project names none on today's card.
const shell: WorkbenchFixtures = { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true, inboxSessions: rows, unreadBySession: unread };
const allTab = { 'vibe-remote:inbox-filter': JSON.stringify({ tab: 'all', leftAt: 0 }) };

const plain = workbenchFixtures(config, shell);
const everything = workbenchFixtures(config, { ...shell, storage: allTab });
// More unread conversations than the loaded page holds (the counts cover every page): the row's widest number.
const many = workbenchFixtures(config, { ...shell, unreadBySession: { ...unread, ...Object.fromEntries(Array.from({ length: 105 }, (_, at) => [`ses_far_${at}`, 1])) } });
const clear = workbenchFixtures(config, { ...shell, inboxSessions: rows.map((row) => ({ ...row, unread: false, unread_count: 0 })), unreadBySession: {} });
const loading = workbenchFixtures(config, { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true, inboxLoading: true });
// A Session asks for a secret: the request waits on top, above both tabs.
const approval = workbenchFixtures(
  { ...vaultApi({ grants: [], requests: [accessRequest] }), ...config, '/api/vault/requests/vrq_access': { ok: true, request: accessRequest } },
  { ...shell, storage: { [VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox]: JSON.stringify({ state: 'open' }) } },
);

// The page, and a conversation opened from it, inside the shipped AppShell with its header and tab bar.
const pages = (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxLabPage />} />
      <Route path="/chat/:sessionId" element={<InboxLabReading />} />
    </Route>
  </Routes>
);
const desk = consolePage(<InboxLabPage />);

const NAMES: Record<InboxVariant, string> = { today: '今天', one: '1（产品伙伴的描述）', two: '2（设计师的）' };
const status = (way: InboxVariant) => (way === 'today' ? ('shipped' as const) : ('proposed' as const));
const phone = (way: InboxVariant, name: string, title: string, fixtures: WorkbenchFixtures, extra: Partial<FrameSpec> = {}, muted = false): FrameSpec => ({
  name: name ? `${way}-${name}` : way,
  title: `${NAMES[way]} · ${title}`,
  width: 390,
  height: 844,
  status: status(way),
  route: '/inbox',
  fixtures,
  render: () => <InboxLab variant={way} strip={false} muted={muted ? { sessions: false } : undefined}>{pages}</InboxLab>,
  ...extra,
});

const designFrames = frames([
  {
    name: 'try',
    title: '拿在手里试：上面换三种，点开一个会话再回来，左右滑一行',
    width: 390,
    height: 844,
    status: 'proposed',
    route: '/inbox',
    fixtures: approval,
    render: () => {
      const first = asked.get('v');
      return <InboxLab variant={isInboxVariant(first) ? first : 'today'}>{pages}</InboxLab>;
    },
  },
  ...INBOX_VARIANTS.flatMap((way): FrameSpec[] => [
    phone(way, '', '手机 · 未读', plain),
    phone(way, 'all', '手机 · 全部', everything, { height: 1180 }),
    phone(way, 'approval', '手机 · 有一个请求在等', approval),
    phone(way, 'clear', '手机 · 没有未读的', clear),
    phone(way, 'loading', '手机 · 第一次加载', loading, { themes: ['light'] }),
    phone(way, 'muted', '手机 · 普通会话的通知关了', plain, { themes: ['light'] }, true),
    {
      name: `${way}-desk`,
      title: `${NAMES[way]} · 桌面 · 全部`,
      width: 1192,
      height: 1100,
      status: status(way),
      route: '/inbox',
      fixtures: everything,
      render: () => <InboxLab variant={way} strip={false}>{desk()}</InboxLab>,
    },
    {
      name: `${way}-peek`,
      title: `${NAMES[way]} · 桌面 · 侧栏旁的浮层`,
      width: 420,
      height: 520,
      status: status(way),
      themes: ['light'],
      fixtures: plain,
      render: () => (
        <InboxLab variant={way} strip={false}>
          <Popover open>
            <PopoverAnchor className="absolute left-0 top-4 size-px" />
            <InboxLabPeek />
          </Popover>
        </InboxLab>
      ),
    },
  ]),
  phone('two', 'clear-unread', '手机 · 没有未读的，他点了「未读」', clear, { click: ['[data-inbox-filter="unread"]'] }),
  phone('one', 'menu', '手机 · ⋯ 里面', plain, { click: ['[data-inbox-more]'], themes: ['light'] }),
  phone('two', 'bell', '手机 · 点开铃铛', plain, { click: ['[data-inbox-bell]'] }),
  phone('two', 'marked', '手机 · 未读里点了「全部已读」，可以撤销', plain, { click: ['[data-inbox-markall]'] }),
  phone('two', 'all-marked', '手机 · 全部里点了「全部已读」，可以撤销', everything, { click: ['[data-inbox-markall]'], themes: ['light'] }),
  phone('two', 'many', '最窄的手机 · 99+ 个没读的，普通会话的通知关了', many, { width: 375, themes: ['light'] }, true),
  ...(['one', 'two'] as const).map((way): FrameSpec => ({
    name: `${way}-desk-hover`,
    title: `${NAMES[way]} · 桌面 · 鼠标停在一条没读的上`,
    width: 1192,
    height: 700,
    status: 'proposed',
    themes: ['light'],
    route: '/inbox',
    fixtures: everything,
    hover: '[data-inbox-entry][data-unread] >> nth=1',
    render: () => <InboxLab variant={way} strip={false}>{desk()}</InboxLab>,
  })),
]);

export default designFrames;
