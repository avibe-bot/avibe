// Topics as ONE list, drawn by the shipped product components (`ProjectsPage` / `TopicsHome`,
// `TopicsPlacePage`, `WorkbenchSidebar` / `SidebarTopics`, `TopicRowMenu`, `MovePlacesList`,
// `MoveSharedConfirmDialog`, `ChatPage`) on `TopicListContext` + `TopicUnreadContext` fixtures.
//
// Two future steps the product does not render yet remain marked `proposed` in `kit/topics.tsx`:
//   - `phone-main-chat-line`: quiet topic-entry line below a partner's reply in its main chat
//   - `desktop-drag`: dragging a topic row with the mouse between Projects or out to root
//
// The plus and a partner's topic opened live in `topics/plus` (`plus.design.tsx`).
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import { BotFace } from '@/components/workbench/bots/BotFace';
import { TopicsPlacePage } from '@/components/workbench/topics/TopicsPlacePage';
import type { Bot } from '@/lib/bots';
import type { TopicPlace, TopicRowData } from '@/lib/topicList/types';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { SidebarDragProposal, TopicLineProposal } from '../../kit/topics';
import { DesktopScreen } from '../../shell/DesktopScreen';
import {
  botConversationApi,
  demoBots,
  demoProjects,
  inboxRow,
  message,
  session,
  type TopicListFixture,
  type WorkbenchFixtures,
} from '../../shell/fixtures';
import { PatchedScreen } from '../../shell/PatchedScreen';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { agentsApi } from '../../shell/teamFixtures';
import { agentSays, at, CHAT_ID, chatFixtures, chatPhone, chatRoute, userSays, withChatProviders } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The topics (shipped `TopicRowData` fixtures) -----

const [mainBot, cso, pm] = demoBots;
const HOUR = 60;
const DAY = 24 * HOUR;

interface TopicSeed {
  row: TopicRowData;
  home: TopicPlace;
  minutes: number;
  sentenceText: string;
}

const partnerTopic = (
  id: string,
  bot: Bot,
  minutes: number,
  title: string,
  sentenceText: string,
): TopicSeed => {
  const iso = at(minutes);
  return {
    home: null,
    minutes,
    sentenceText,
    row: {
      ...session(id, '', title, {
        scope_id: `avibe::topic::${id}`,
        project_id: null,
        agent_id: null,
        agent_name: null,
        agent_backend: null,
        agent_variant: null,
        model: null,
        reasoning_effort: null,
        visibility: 'topic',
        agent_status: 'idle',
        native_session_id: null,
        updated_at: iso,
        last_active_at: iso,
      }),
      partner: bot.handle,
      sentence: sentenceText ? { text: sentenceText, message_id: `msg_${id}`, at: iso } : null,
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
};

const chatTopic = (
  id: string,
  home: string,
  backend: string,
  minutes: number,
  title: string,
  sentenceText: string,
  state?: 'running' | 'failed',
): TopicSeed => {
  const iso = at(minutes);
  return {
    home,
    minutes,
    sentenceText,
    row: {
      ...session(id, home, title, {
        agent_id: `agent_${backend}`,
        agent_name: backend,
        agent_backend: backend,
        agent_variant: backend,
        visibility: 'foreground',
        agent_status: state ?? 'idle',
        native_session_id: `native_${id}`,
        updated_at: iso,
        last_active_at: iso,
      }),
      partner: null,
      sentence: sentenceText ? { text: sentenceText, message_id: `msg_${id}`, at: iso } : null,
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
};

/** Partners' topics, in no Project. */
const rootTopics: TopicSeed[] = [
  partnerTopic('ses_topic_pricing', pm, 12, pick('定价页：先出三版', 'Pricing page: three versions first'), pick('三版明早给你，都用真实的套餐数据。', 'Three versions by tomorrow morning, all on the real plans.')),
  partnerTopic('ses_topic_deps', cso, 2 * HOUR, pick('依赖升级周报', 'Weekly dependency report'), pick('两个高危已经修掉，剩一个在等上游发版。', 'Two high-severity issues are fixed; one waits for an upstream release.')),
  partnerTopic('ses_topic_onboarding', pm, 5 * HOUR, pick('新手引导太长', 'Onboarding is too long'), pick('砍到三步了，第二步的文案有两个写法。', 'Cut to three steps. The second one has two wordings.')),
  partnerTopic('ses_topic_release', mainBot, DAY, pick('周五的发布检查', "Friday's release check"), pick('清单过了一遍，只差桌面端的签名。', 'Went through the list; only the Desktop signature is missing.')),
  partnerTopic('ses_topic_logs', cso, DAY + 3 * HOUR, pick('谁能读生产日志', 'Who can read production logs'), pick('现在是四个人，我建议收到两个。', 'Four people today; I suggest two.')),
  partnerTopic('ses_topic_interviews', pm, 2 * DAY, pick('用户访谈整理', 'Interview notes'), pick('八场访谈归成了五个主题。', 'Eight interviews, sorted into five themes.')),
  partnerTopic('ses_topic_backups', mainBot, 3 * DAY, pick('备份放哪', 'Where backups go'), pick('先放本机和一块外置盘。', 'On this Mac and one external disk for now.')),
];

/** Existing chats: each a topic with its own Agent's mark. */
const chatTitle = pick('移动端交互设计', 'Mobile interaction design');
const chats: TopicSeed[] = [
  chatTopic('ses_avibe_notes', 'proj_avibe', 'vibey', 1, pick('给发布说明配图', 'Pictures for the release notes'), '', 'running'),
  chatTopic('ses_demo_cache', 'proj_avibe', 'vibey', 4, pick('修复中途断缓存', 'Fix the cache break mid-turn'), pick('定位到了：续传时缓存键少了模型名。', 'Found it: the cache key lacks the model name on resume.'), 'running'),
  chatTopic(CHAT_ID, 'proj_avibe', 'vibey', 20, chatTitle, pick('底部标签栏改成五个，中间是主伙伴。', 'Five tabs at the bottom, the main partner in the middle.')),
  chatTopic('ses_demo_pr', 'proj_avibe', 'codex', 40, pick('PR #3073 交付', 'Deliver PR #3073'), pick('CI 全绿，评审还差一轮。', 'CI is green; one review round to go.')),
  chatTopic('ses_demo_inbox', 'proj_avibe', 'claude', 3 * HOUR, pick('收件箱分类设计', 'Inbox sections'), pick('伙伴排第一组，其余按项目分。', 'Partners first, the rest by project.')),
  chatTopic('ses_avibe_update', 'proj_avibe', 'vibey', 6 * HOUR, pick('桌面端自动更新', 'Desktop self-update'), pick('回滚路径测过了，两次都回到旧版本。', 'Rollback tested twice; both returned to the old version.')),
  chatTopic('ses_avibe_voice', 'proj_avibe', 'codex', 9 * HOUR, pick('语音输入的延迟', 'Voice input latency'), pick('首字延迟从 900 毫秒降到 380。', 'First-word delay is down from 900 ms to 380.')),
  chatTopic('ses_avibe_drag', 'proj_avibe', 'vibey', DAY, pick('侧边栏拖拽排序', 'Drag to reorder the sidebar'), pick('拖到边缘会自动滚动了。', 'Dragging to the edge now scrolls.')),
  chatTopic('ses_avibe_search', 'proj_avibe', 'claude', DAY + 4 * HOUR, pick('设置页搜索', 'Search in Settings'), pick('能搜到开关的名字和说明。', 'It finds switches by name and description.')),
  chatTopic('ses_avibe_export', 'proj_avibe', 'vibey', 2 * DAY, pick('导出聊天记录', 'Export a chat'), pick('导出成 Markdown，附件单独一个文件夹。', 'Exports Markdown, attachments in a folder of their own.')),
  chatTopic('ses_avibe_push', 'proj_avibe', 'claude', 3 * DAY, pick('推送通知的文案', 'Push notification copy'), pick('三种长度都写了一版。', 'One version in each of three lengths.')),
  chatTopic('ses_avibe_start', 'proj_avibe', 'codex', 4 * DAY, pick('启动速度', 'Start-up time'), pick('冷启动 2.1 秒，目标是 1.5。', 'Cold start is 2.1 s; the aim is 1.5.')),
  chatTopic('ses_gas', 'proj_chainbot', 'codex', 9, pick('Gas 优化方案', 'Gas optimisation'), pick('批量转账能省三成手续费。', 'Batched transfers save about a third of the fee.'), 'running'),
  chatTopic('ses_audit', 'proj_chainbot', 'claude', 2 * HOUR, pick('合约审计', 'Contract audit'), pick('重入检查过了，剩权限这一项。', 'Re-entrancy is checked; permissions are left.')),
  chatTopic('ses_bridge', 'proj_chainbot', 'vibey', 7 * HOUR, pick('跨链桥风控', 'Bridge risk limits'), pick('单笔上限定在五万。', 'The limit for one transfer is fifty thousand.')),
  chatTopic('ses_oracle', 'proj_chainbot', 'vibey', DAY, pick('预言机延迟排查', 'Oracle delay'), pick('延迟来自第二个数据源。', 'The delay comes from the second data source.'), 'failed'),
  chatTopic('ses_testnet', 'proj_chainbot', 'codex', 2 * DAY, pick('测试网部署', 'Testnet deployment'), pick('三个合约都已部署，地址在说明里。', 'All three contracts are deployed; the addresses are in the notes.')),
  chatTopic('ses_fees', 'proj_chainbot', 'claude', 5 * DAY, pick('手续费模型', 'Fee model'), pick('按交易量分三档。', 'Three tiers by volume.')),
  chatTopic('ses_relay_1', 'proj_relay', 'vibey', 3 * HOUR, pick('中转节点限流', 'Rate limits on relay nodes'), pick('每个节点每分钟六百次。', 'Six hundred a minute for each node.')),
  chatTopic('ses_work_1', 'proj_work', 'vibey', 5 * HOUR, pick('周报整理', 'Weekly report'), pick('这周的三件事已经列好。', 'This week in three items.')),
  chatTopic('ses_work_2', 'proj_work', 'claude', DAY, pick('面试题库', 'Interview questions'), pick('补了十道系统设计题。', 'Ten system-design questions added.')),
  chatTopic('ses_work_3', 'proj_work', 'codex', 2 * DAY, pick('季度 OKR 草稿', 'Quarterly OKR draft'), pick('三个目标，每个两到三条结果。', 'Three objectives, two or three results each.')),
];

/** How many topics each Project holds; the page has loaded only the newest of them. */
const TOTAL: Record<string, number> = { proj_avibe: 48, proj_chainbot: 6, proj_relay: 14, proj_work: 23, proj_article: 3, proj_askill: 2 };

// ----- Unread: counted once by the product's `countTopicUnread` -----

const calm: Record<string, number> = { ses_topic_pricing: 1, ses_topic_onboarding: 1, ses_demo_pr: 2 };
const busy: Record<string, number> = {
  ...calm,
  ses_topic_interviews: 2,
  ses_topic_backups: 1,
  ses_avibe_update: 1,
  ses_avibe_export: 2,
  ses_relay_1: 4,
  ses_work_2: 1,
  ses_work_3: 12,
};
const busyOlder: Record<string, Record<string, number>> = {
  proj_avibe: { ses_avibe_older_a: 2, ses_avibe_older_b: 1 },
};

interface ListOptions {
  /** The first day: every chat has a Project, nothing stands at the root. */
  firstDay?: boolean;
  open?: string[];
  unread?: Record<string, number>;
  /** Unread in topics the page has not loaded yet, by Project. */
  older?: Record<string, Record<string, number>>;
  /** Projects where moving a topic asks for shared-project confirmation. */
  sharedProjects?: string[];
}

function buildTopicListFixture({
  firstDay = false,
  open = [],
  older = {},
  sharedProjects,
}: ListOptions = {}): { fixture: TopicListFixture; all: TopicSeed[] } {
  const all = [...(firstDay ? [] : rootTopics), ...chats].sort((a, b) => a.minutes - b.minutes);
  const root = all.filter((seed) => seed.home === null).map((seed) => seed.row);
  const byProject: Record<string, TopicRowData[]> = {};
  const totalByProject: Record<string, number> = {};
  for (const project of demoProjects) {
    const rows = all.filter((seed) => seed.home === project.id).map((seed) => seed.row);
    byProject[project.id] = rows;
    totalByProject[project.id] = Math.max(TOTAL[project.id] ?? rows.length, rows.length);
  }
  const unreadPlaces: Record<string, TopicPlace> = {};
  for (const [projectId, olderMap] of Object.entries(older)) {
    for (const sessionId of Object.keys(olderMap)) {
      unreadPlaces[sessionId] = projectId;
    }
  }
  return {
    fixture: {
      root,
      rootTotal: root.length,
      byProject,
      totalByProject,
      open,
      unreadPlaces,
      sharedProjects,
    },
    all,
  };
}

/** What the shell serves beside the page: Projects, partners, real `TopicListFixture`, and unread counts. */
function shellOf(options: ListOptions = {}, extra: WorkbenchFixtures = {}): WorkbenchFixtures {
  const unread = options.unread ?? calm;
  const older = options.older ?? {};
  const { fixture, all } = buildTopicListFixture(options);
  const olderCounts = Object.assign({}, ...Object.values(older)) as Record<string, number>;
  const seen = all.filter((seed) => (unread[seed.row.id] ?? 0) > 0);
  const unreadBySession: Record<string, number> = {
    ...Object.fromEntries(seen.map((seed) => [seed.row.id, unread[seed.row.id]])),
    ...olderCounts,
  };
  return {
    projects: demoProjects,
    bots: demoBots,
    botStatus: {},
    topicList: fixture,
    unreadBySession,
    inboxSessions: seen.map((seed) =>
      inboxRow(
        seed.row.id,
        demoProjects.find((project) => project.id === seed.home)?.display_name ?? null,
        seed.row.title ?? '',
        seed.sentenceText,
        seed.minutes,
        unread[seed.row.id],
      ),
    ),
    ...extra,
  };
}

const HERE = '/projects';
const AVIBE = ['proj_avibe'];
const aChat = 'ses_demo_pr';
const noHandovers = (sessionId: string) => ({ [`/api/sessions/${sessionId}/browser-handovers`]: { handovers: [] } });
const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };
const folded = { 'avibe.sidebar.sections.v1': JSON.stringify({ projects: false }) };

// ----- Shipped phone frames (`ProjectsPage` -> `TopicsWorkbenchPage`, `TopicsPlacePage`) -----

const workbenchTab = phoneShell('/projects', <ProjectsPage />);
const phone = (
  name: string,
  title: string,
  height: number,
  options: ListOptions,
  click?: FrameStep[],
): FrameSpec => ({
  name,
  title,
  width: 390,
  height,
  status: 'shipped',
  route: HERE,
  fixtures: workbenchFixtures(anyLanguage, shellOf(options)),
  click,
  render: workbenchTab,
});

const phoneRowMenuTrigger = `[data-flip-id="${aChat}"] button[aria-label="{t:workbench.sessionActions}"]`;
const clickMove = '[data-topic-action="move"]';
const clickChainbot = '[data-topic-place="proj_chainbot"]';

// ----- Shipped desktop & sidebar frames (`DesktopScreen` -> `WorkbenchSidebar` -> `SidebarTopics`) -----

const conversation = [
  userSays(pick('底部的标签栏想改一下：主伙伴放中间。', 'I would like to change the tab bar: the main partner in the middle.'), 26),
  agentSays(pick('底部标签栏改成五个，中间是主伙伴。左边收件箱和工作台，右边能力和 Apps；按住中间可以直接说话。', 'Five tabs at the bottom, the main partner in the middle. Inbox and Workbench on the left, Capabilities and Apps on the right; holding the middle one speaks to it.'), 20),
];

const desktop = (
  name: string,
  title: string,
  options: ListOptions,
  { height = 900, click }: { height?: number; click?: FrameStep[] } = {},
): FrameSpec => ({
  name,
  title,
  width: 1440,
  height,
  status: 'shipped',
  route: chatRoute(),
  fixtures: chatFixtures({
    session: { title: chatTitle },
    messages: conversation,
    api: { ...noHandovers(CHAT_ID), ...anyLanguage },
    extra: shellOf(options),
  }),
  click,
  render: () => withChatProviders(<DesktopScreen />),
});

const desktopRowMenuSteps: FrameStep[] = [
  { hover: `[data-topic="${aChat}"]` },
  `[data-topic="${aChat}"] [data-topic-ellipsis-slot] button`,
];

const side = (
  name: string,
  title: string,
  height: number,
  options: ListOptions,
  extra: WorkbenchFixtures = {},
): FrameSpec => ({
  name,
  title,
  width: 248,
  height,
  status: 'shipped',
  fixtures: workbenchFixtures(anyLanguage, shellOf(options, extra)),
  render: () => (
    <SidebarColumn>
      <WorkbenchSidebar />
    </SidebarColumn>
  ),
});

// ----- Proposal frames (unshipped steps kept clearly marked `proposed` in `kit/topics.tsx`) -----

const pricing = rootTopics[0];
const mainChat = [
  message(pm.session_id, 'm1', 'user', pick('定价页想改版，先出几版看看。', 'I want to redo the pricing page. A few versions first.'), 16),
  message(pm.session_id, 'm2', 'agent', pick('好，这件事我单独开一个话题来做。三版明早给你，都用真实的套餐数据。', "Good, I'll take this in a topic of its own. Three versions by tomorrow morning, all on the real plans."), 14),
];
const lineUnder = (root: HTMLElement) => root.querySelector('[data-message-id="m2"]');
const mainChatFixtures = workbenchFixtures(
  { ...agentsApi, ...botConversationApi(pm, demoBots, mainChat), ...noHandovers(pm.session_id), ...anyLanguage },
  shellOf(),
);
const partnerMainChatProposal = () => (
  <PatchedScreen
    patches={[
      {
        key: 'line',
        find: lineUnder,
        place: 'after',
        className: 'flex w-full',
        node: <TopicLineProposal topic={pricing.row} opener={<BotFace avatar={pm.avatar} name={pm.display_name} size={16} inList />} />,
      },
    ]}
  >
    {chatPhone()}
  </PatchedScreen>
);

const sidebarTopicList = (root: HTMLElement) => root.querySelector('#workbench-topic-list');
const dragOptions: ListOptions = { firstDay: true, open: ['proj_chainbot'] };
const dragProposal = (): FrameSpec => {
  const { fixture } = buildTopicListFixture(dragOptions);
  return {
    name: 'desktop-drag',
    title: '桌面 · 拖动的那一刻（提案，未实现）：指针下的项目亮起；根上没有话题时也有地方拖出项目',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { title: chatTitle },
      messages: conversation,
      api: { ...noHandovers(CHAT_ID), ...anyLanguage },
      extra: shellOf(dragOptions),
    }),
    render: () =>
      withChatProviders(
        <PatchedScreen
          patches={[
            {
              key: 'drag',
              find: sidebarTopicList,
              place: 'replace',
              className: 'flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto pr-0.5',
              node: (
                <SidebarDragProposal
                  rootRows={fixture.root ?? []}
                  projects={demoProjects}
                  rowsByProject={fixture.byProject ?? {}}
                  openProjects={new Set(['proj_chainbot'])}
                  unreadBySession={calm}
                  selectedSessionId={CHAT_ID}
                  draggedSessionId="ses_audit"
                  overProjectId="proj_avibe"
                  rootLabel={pick('不放进项目', 'No project')}
                />
              ),
            },
          ]}
        >
          <DesktopScreen />
        </PatchedScreen>,
      ),
  };
};

const designFrames = frames([
  // The phone (shipped).
  phone('phone', '手机 · 工作台 · 一个列表：不在项目里的话题，然后是项目', 1180, {}),
  phone('phone-first-day', '手机 · 第一天：原有的对话都在项目里，根上什么都没有', 844, { firstDay: true }),
  phone('phone-project-open', '手机 · 同一个项目打开：项目不带数字，数字在话题上；最新 8 个，然后「加载更多」', 1180, { firstDay: true, open: AVIBE }),
  phone('phone-small-project', '手机 · 小项目打开：没有「加载更多」那一行；失败的对话在脸上留一个不动的红点', 1080, { firstDay: true, open: ['proj_chainbot'] }),
  phone('phone-unread-closed', '手机 · 未读很多的一天：合着的项目带总数，下面什么都没有', 1180, { unread: busy, older: busyOlder }),
  phone('phone-unread-open', '手机 · 同一天，项目打开：数字在话题上', 1180, { firstDay: true, open: AVIBE, unread: busy, older: busyOlder }),
  {
    name: 'phone-all',
    title: '手机 · 一个项目的全部话题：还没加载的未读在「加载更多」上',
    width: 390,
    height: 1000,
    status: 'shipped',
    route: '/topics/proj_avibe',
    fixtures: workbenchFixtures(anyLanguage, shellOf({ firstDay: true, unread: busy, older: busyOlder })),
    render: phoneShell('/topics/:place', <TopicsPlacePage />),
  },
  phone('phone-row-menu', '手机 · 一个话题的 ⋯ 或长按：移到…、重命名、置顶、归档，下面是复刻和隐藏', 844, { firstDay: true, open: AVIBE }, [phoneRowMenuTrigger]),
  phone('phone-move', '手机 · 移到…：先是「不放进项目」，然后是项目', 844, { firstDay: true, open: AVIBE }, [phoneRowMenuTrigger, clickMove]),
  phone('phone-move-ask', '手机 · 移进别人也能看的项目之前问一次', 844, { firstDay: true, open: AVIBE, sharedProjects: ['proj_chainbot'] }, [phoneRowMenuTrigger, clickMove, clickChainbot]),
  {
    name: 'phone-main-chat-line',
    title: '手机 · 伙伴的主对话（提案，未实现）：第一次回答下面，进话题的那一行',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(pm.session_id),
    fixtures: mainChatFixtures,
    render: partnerMainChatProposal,
  },
  // The desktop (shipped, except desktop-drag proposal).
  desktop('desktop', '桌面 · 侧边栏里的一个列表；正在读的话题是选中的那一行', { open: AVIBE }, { height: 1100 }),
  desktop('desktop-row-menu', '桌面 · 指针下的 ⋯ 或右键', { firstDay: true, open: AVIBE }, { click: desktopRowMenuSteps }),
  desktop('desktop-move', '桌面 · 移到…', { firstDay: true, open: AVIBE }, { click: [...desktopRowMenuSteps, clickMove] }),
  desktop('desktop-move-ask', '桌面 · 移进别人也能看的项目之前问一次', { firstDay: true, open: AVIBE, sharedProjects: ['proj_chainbot'] }, { click: [...desktopRowMenuSteps, clickMove, clickChainbot] }),
  dragProposal(),
  side('sidebar-first-day', '侧边栏 · 第一天：合着的项目带总数，下面什么都没有', 640, { firstDay: true }),
  side('sidebar-project-open', '侧边栏 · 同一个项目打开：项目不带数字，数字在话题上', 920, { firstDay: true, open: AVIBE }),
  side('sidebar-folded', '侧边栏 · 整段折起：总数在标题上', 420, {}, { storage: folded }),
  side('sidebar-unread', '侧边栏 · 未读很多的一天：合着的项目带总数，打开的在话题上', 1100, { open: AVIBE, unread: busy, older: busyOlder }),
]);

export default designFrames;
