// A proposal: the eyes of the chat in a row of the topic list, in the place of the unread count
// (ui/design: topics/seen-in-row/*). They say what they say in the chat: the partner has taken in the reader's
// last message there and has not answered yet. A count wins the place; else the eyes; else nothing, as today.
// Every row is the shipped one (`TopicRow`, `InboxRow`, `SidebarTopicRow`) on fixtures with the made-up design
// cast; the eyes are laid over it by `EyesInRows`. Each frame has its twin of today (`*-today`), the same
// fixtures without the eyes, so the two can be laid over each other.
import type { ReactNode } from 'react';
import { Route, Routes } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { InboxPage } from '@/components/workbench/InboxPage';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import type { InboxSession } from '@/context/ApiContext';
import type { Bot } from '@/lib/bots';
import type { TopicRowData } from '@/lib/topicList/types';

import { frames, type FrameSpec } from '../../frame';
import { EyesInRows } from '../../kit/seen-in-row';
import { demoBots, demoProjects, inboxRow, session, type TopicListFixture, type WorkbenchFixtures } from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { at } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const [mainBot, cso, pm] = demoBots;
const HOUR = 60;
const DAY = 24 * HOUR;
const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };

// ----- The topic list: eight topics, five in no Project and three in an open one -----

interface Seed {
  row: TopicRowData;
  unread: number;
  minutes: number;
}
function topic(
  id: string,
  who: Bot | 'vibey' | 'codex' | 'claude',
  place: string | null,
  minutes: number,
  title: string,
  said: string,
  { unread = 0, pinned = false }: { unread?: number; pinned?: boolean } = {},
): Seed {
  const iso = at(minutes);
  const partner = typeof who === 'string' ? null : who;
  const backend = typeof who === 'string' ? who : null;
  return {
    unread,
    minutes,
    row: {
      ...session(id, place ?? '', title, {
        scope_id: place ? `avibe::project::${place}` : `avibe::topic::${id}`,
        project_id: place,
        agent_id: backend ? `agent_${backend}` : null,
        agent_name: backend,
        agent_backend: backend,
        agent_variant: backend,
        model: null,
        reasoning_effort: null,
        visibility: partner ? 'topic' : 'foreground',
        agent_status: 'idle',
        native_session_id: backend ? `native_${id}` : null,
        updated_at: iso,
        last_active_at: iso,
        pinned,
      }),
      partner: partner?.handle ?? null,
      sentence: { text: said, message_id: `msg_${id}`, at: iso },
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
}

/** The topic whose partner has the reader's last message and has not answered yet. */
const SEEN = 'ses_eye_notes';
const root: Seed[] = [
  topic(SEEN, pm, null, 1, '3.2 的更新说明', '草稿在这里，标题只留两个字'),
  topic('ses_eye_pricing', pm, null, 12, '定价页：先出三版', '三版明早给你，都用真实的套餐数据', { unread: 2 }),
  topic('ses_eye_refunds', cso, null, 40, '把上个季度每个渠道的退款原因按周汇总成一张表，周五前给财务看', '按周汇总好了，一共十三周…'),
  topic('ses_eye_release', mainBot, null, 2 * HOUR, '周五的发布检查', '清单过了一遍，只差桌面端的签名', { unread: 1, pinned: true }),
  topic('ses_eye_weekly', 'vibey', null, 3 * HOUR, '周报草稿', '三段都写好了，数字等你确认'),
];
const inProject: Seed[] = [
  topic('ses_eye_pr', 'codex', 'proj_avibe', 5 * HOUR, 'PR #3073 交付', 'CI 全绿，评审还差一轮'),
  topic('ses_eye_voice', 'vibey', 'proj_avibe', DAY + 2 * HOUR, '语音输入的延迟', '首字延迟从 900 毫秒降到 380'),
  topic('ses_eye_inbox', 'claude', 'proj_avibe', 2 * DAY, '收件箱分类设计', '伙伴排第一组，其余按项目分…'),
];
const all = [...root, ...inProject];
const topicList: TopicListFixture = {
  root: root.map((each) => each.row),
  rootTotal: root.length,
  byProject: Object.fromEntries(demoProjects.map((project) => [project.id, project.id === 'proj_avibe' ? inProject.map((each) => each.row) : []])),
  totalByProject: { proj_avibe: inProject.length, proj_chainbot: 6, proj_relay: 14, proj_work: 23, proj_article: 3, proj_askill: 2 },
  open: ['proj_avibe'],
};
const counted = all.filter((each) => each.unread > 0);
const topics = workbenchFixtures(anyLanguage, {
  projects: demoProjects,
  bots: demoBots,
  botStatus: {},
  topicList,
  unreadBySession: Object.fromEntries(counted.map((each) => [each.row.id, each.unread])),
  inboxSessions: counted.map((each) => inboxRow(each.row.id, null, each.row.title ?? '', each.row.sentence?.text ?? '', each.minutes, each.unread)),
});

// ----- The Inbox, All: the same row; ordinary Sessions are muted here, so their count is grey -----

const heard = (
  id: string,
  project: string | null,
  title: string,
  said: string,
  minutes: number,
  unread = 0,
  who: Pick<InboxSession, 'partner' | 'agent_backend'> = {},
): InboxSession => inboxRow(id, project, title, said, minutes, unread, { ...who, summary: { text: said } });
/** The partner's main chat: it has the reader's last message and has not answered yet. */
const SEEN_CHAT = 'ses_pm';
const conversations: InboxSession[] = [
  heard(SEEN_CHAT, null, '', '好，记下了', 1),
  heard('ses_in_pricing', null, '定价页：先出三版', '三版明早给你，都用真实的套餐数据', 12, 3, { partner: 'pm', agent_backend: 'vibey' }),
  heard('ses_in_pr', 'avibe', 'PR #3073 交付', 'CI 失败：unit-tests (2/8)…', 26, 2, { agent_backend: 'codex' }),
  heard('ses_cso', null, '', 'avault 依赖里发现 2 个高危漏洞…', 52, 1),
  heard('ses_in_refunds', null, '把上个季度每个渠道的退款原因按周汇总成一张表，周五前给财务看', '按周汇总好了，一共十三周…', 2 * HOUR, 0, { partner: 'cso', agent_backend: 'vibey' }),
  heard('ses_in_weekly', null, '周报草稿', '三段都写好了，数字等你确认', 3 * HOUR, 0, { agent_backend: 'vibey' }),
  heard('ses_main', null, '', '要现在就发给财务吗？', 4 * HOUR),
  heard('ses_in_logs', null, '谁能读生产日志', '现在是四个人，我建议收到两个', 3 * DAY, 0, { agent_backend: 'codex' }),
];
const inbox = workbenchFixtures(anyLanguage, {
  projects: demoProjects,
  bots: demoBots,
  botStatus: {},
  topicList: true,
  inboxSessions: conversations,
  unreadBySession: Object.fromEntries(conversations.filter((each) => each.unread_count > 0).map((each) => [each.session_id, each.unread_count])),
  storage: { 'vibe-remote:inbox-filter': JSON.stringify({ tab: 'all', leftAt: 0 }) },
  notificationPreferences: { sessions: false },
});

// ----- The pages, as they ship -----

const workbenchTab = phoneShell('/projects', <ProjectsPage />);
const inboxTab = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
    </Route>
  </Routes>
);
const sidebar = () => (
  <SidebarColumn>
    <WorkbenchSidebar />
  </SidebarColumn>
);

/** A frame of today, and the same one with the eyes. */
function pair(
  name: string,
  title: string,
  spec: Pick<FrameSpec, 'width' | 'height' | 'route' | 'fixtures'>,
  page: () => ReactNode,
  eyes: Record<string, number>,
): FrameSpec[] {
  return [
    { ...spec, name, title, status: 'proposed', render: () => <EyesInRows eyes={eyes}>{page()}</EyesInRows> },
    { ...spec, name: `${name}-today`, title: `${title}（今天）`, status: 'shipped', render: page },
  ];
}

const designFrames = frames([
  ...pair('phone', '话题列表 · 手机 · 伙伴看到了、还没回：眼睛站在未读数的位置', { width: 390, height: 844, route: '/projects', fixtures: topics }, workbenchTab, { [SEEN]: 16 }),
  ...pair('inbox', '收件箱 · 手机 · 同一种行：眼睛、薄荷色的数、静音的灰数', { width: 390, height: 844, route: '/inbox', fixtures: inbox }, inboxTab, { [SEEN_CHAT]: 16 }),
  ...pair('side', '桌面侧边栏 · 一行的话题：眼睛站在数的那一列', { width: 248, height: 720, fixtures: topics }, sidebar, { [SEEN]: 14 }),
  // For choosing the size against the count: three sizes on three quiet rows, a count above and below.
  {
    name: 'sizes',
    title: '挑大小用：14、16、18 各一行，上下都有数',
    width: 390,
    height: 844,
    status: 'proposed',
    themes: ['light'],
    route: '/projects',
    fixtures: topics,
    render: () => <EyesInRows eyes={{ [SEEN]: 14, ses_eye_refunds: 16, ses_eye_weekly: 18 }}>{workbenchTab()}</EyesInRows>,
  },
]);

export default designFrames;
