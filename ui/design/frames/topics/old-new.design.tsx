// SCRATCH, for one picture (never merged): the phone's list as it was (Projects and chats, one line a
// row, a grey number of chats on each Project) and as it is with the topic list on (a face, a title and
// a sentence a row; no grey number; a green number of unread on a folded Project), on the same Projects
// and the same chats, at the same phone size. Both are the shipped page. The topic list's own reads are
// not served by the design shell yet, so its two contexts get their values here; every name is made up.
import type { WorkbenchSession } from '@/context/ApiContext';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import type { TopicGroup, TopicRowData, TopicUnread } from '@/lib/topicList/types';
import { TopicListContext, type TopicListStore } from '@/lib/topicList/useTopicList';
import { TopicUnreadContext } from '@/lib/topicList/useTopicUnread';

import { frames } from '../../frame';
import { demoBots, demoProjects, session, type WorkbenchFixtures } from '../../shell/fixtures';
import { at } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const HOUR = 60;
const DAY = 24 * HOUR;

interface Seed {
  id: string;
  project: string;
  backend: string;
  minutes: number;
  title: string;
  sentence: string;
  status?: WorkbenchSession['agent_status'];
}
const seed = (id: string, project: string, backend: string, minutes: number, title: string, sentence: string, status?: Seed['status']): Seed => ({ id, project, backend, minutes, title, sentence, status });

/** The newest eight of each Project: what either list has on the page. */
const seeds: Seed[] = [
  seed('ses_avibe_notes', 'proj_avibe', 'vibey', 1, '给发布说明配图', '三张都换成了新的列表。', 'running'),
  seed('ses_demo_cache', 'proj_avibe', 'vibey', 4, '修复中途断缓存', '定位到了：续传时缓存键少了模型名。', 'running'),
  seed('ses_avibe_mobile', 'proj_avibe', 'vibey', 20, '移动端交互设计', '底部标签栏改成五个，中间是主伙伴。'),
  seed('ses_demo_pr', 'proj_avibe', 'codex', 40, 'PR #3073 交付', 'CI 全绿，评审还差一轮。'),
  seed('ses_demo_inbox', 'proj_avibe', 'claude', 3 * HOUR, '收件箱分类设计', '伙伴排第一组，其余按项目分。'),
  seed('ses_avibe_update', 'proj_avibe', 'vibey', 6 * HOUR, '桌面端自动更新', '回滚路径测过了，两次都回到旧版本。'),
  seed('ses_avibe_voice', 'proj_avibe', 'codex', 9 * HOUR, '语音输入的延迟', '首字延迟从 900 毫秒降到 380。'),
  seed('ses_avibe_drag', 'proj_avibe', 'vibey', DAY, '侧边栏拖拽排序', '拖到边缘会自动滚动了。', 'failed'),
  seed('ses_gas', 'proj_chainbot', 'codex', 9, 'Gas 优化方案', '批量转账能省三成手续费。', 'running'),
  seed('ses_audit', 'proj_chainbot', 'claude', 2 * HOUR, '合约审计', '重入检查过了，剩权限这一项。'),
  seed('ses_bridge', 'proj_chainbot', 'vibey', 7 * HOUR, '跨链桥风控', '单笔上限定在五万。'),
  seed('ses_oracle', 'proj_chainbot', 'vibey', DAY, '预言机延迟排查', '延迟来自第二个数据源。', 'failed'),
  seed('ses_testnet', 'proj_chainbot', 'codex', 2 * DAY, '测试网部署', '三个合约都已部署，地址在说明里。'),
  seed('ses_fees', 'proj_chainbot', 'claude', 5 * DAY, '手续费模型', '按交易量分三档。'),
  ...Array.from({ length: 8 }, (_, n) => seed(`ses_relay_${n}`, 'proj_relay', 'vibey', (n + 3) * HOUR, `中转节点 ${n + 1}`, '每个节点每分钟六百次。')),
  ...Array.from({ length: 8 }, (_, n) => seed(`ses_work_${n}`, 'proj_work', 'claude', (n + 5) * HOUR, `周报 ${n + 1}`, '这周的三件事已经列好。')),
  ...Array.from({ length: 3 }, (_, n) => seed(`ses_article_${n}`, 'proj_article', 'vibey', (n + 2) * DAY, `文章草稿 ${n + 1}`, '第二节重写了一遍。')),
  ...Array.from({ length: 2 }, (_, n) => seed(`ses_askill_${n}`, 'proj_askill', 'codex', (n + 4) * DAY, `技能整理 ${n + 1}`, '清单已经更新。')),
];
/** How many chats each Project holds in all. */
const TOTAL: Record<string, number> = { proj_avibe: 48, proj_chainbot: 6, proj_relay: 14, proj_work: 23, proj_article: 3, proj_askill: 2 };
// The open Project is a small one, so that the folded ones around it stand on the same screen.
const OPEN = 'proj_chainbot';
const unreadOf: Record<string, number> = { ses_demo_pr: 2, ses_audit: 1, ses_work_2: 3 };

const sessionOf = (each: Seed): WorkbenchSession =>
  session(each.id, each.project, each.title, {
    agent_backend: each.backend,
    agent_variant: each.backend,
    agent_name: each.backend,
    agent_status: each.status ?? 'idle',
    updated_at: at(each.minutes),
    last_active_at: at(each.minutes),
  });
const of = (project: string) => seeds.filter((each) => each.project === project);

const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };
const shell: WorkbenchFixtures = { projects: demoProjects, bots: demoBots, botStatus: {}, unreadBySession: unreadOf };

// ----- As it was -----

const before = workbenchFixtures(anyLanguage, {
  ...shell,
  sessionsByProject: Object.fromEntries(demoProjects.map((project) => [project.id, of(project.id).map(sessionOf)])),
  moreSessions: demoProjects.filter((project) => (TOTAL[project.id] ?? 0) > of(project.id).length).map((project) => project.id),
  expandedProjects: [OPEN],
});

// ----- As it is with the topic list on -----

const rowOf = (each: Seed): TopicRowData => ({
  ...sessionOf(each),
  partner: null,
  sentence: each.sentence ? { text: each.sentence, message_id: `msg_${each.id}`, at: at(each.minutes) } : null,
  sorted_at: at(each.minutes),
  capabilities: { can_chat: true, can_move: true, can_edit: true },
});
const EMPTY: TopicGroup = { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false };
const groupOf = (place: string | null): TopicGroup => {
  if (place === null) return EMPTY;
  const rows = of(place).map(rowOf);
  const total = TOTAL[place] ?? rows.length;
  return { rows: place === OPEN ? rows : null, total, hasMore: total > rows.length, loading: false, loadingMore: false, error: false };
};
const list: TopicListStore = {
  projects: demoProjects,
  projectsLoaded: true,
  projectsError: null,
  group: groupOf,
  isOpen: (projectId) => projectId === OPEN,
  toggle: () => undefined,
  loadMore: () => undefined,
  reload: () => undefined,
  move: async () => 'failed',
};
const unread: TopicUnread = {
  of: (sessionId) => unreadOf[sessionId] ?? 0,
  total: (place) => seeds.filter((each) => each.project === place).reduce((sum, each) => sum + (unreadOf[each.id] ?? 0), 0),
  beyond: () => 0,
  all: () => Object.values(unreadOf).reduce((sum, count) => sum + count, 0),
};

const page = phoneShell('/projects', <ProjectsPage />);
const size = { width: 390, height: 844, status: 'proposed' as const, themes: ['light' as const], route: '/projects' };

export default frames([
  { name: 'old-phone', title: '手机 · 原来的列表', ...size, fixtures: before, render: page },
  {
    name: 'new-phone',
    title: '手机 · 现在的列表',
    ...size,
    fixtures: workbenchFixtures(anyLanguage, { ...shell, topicList: true }),
    render: () => (
      <TopicListContext.Provider value={list}>
        <TopicUnreadContext.Provider value={unread}>{page()}</TopicUnreadContext.Provider>
      </TopicListContext.Provider>
    ),
  },
  { name: 'old-phone-tall', title: '手机 · 原来的列表 · 整页', ...size, height: 1100, fixtures: before, render: page },
  {
    name: 'new-phone-tall',
    title: '手机 · 现在的列表 · 整页',
    ...size,
    height: 1100,
    fixtures: workbenchFixtures(anyLanguage, { ...shell, topicList: true }),
    render: () => (
      <TopicListContext.Provider value={list}>
        <TopicUnreadContext.Provider value={unread}>{page()}</TopicUnreadContext.Provider>
      </TopicListContext.Provider>
    ),
  },
]);
