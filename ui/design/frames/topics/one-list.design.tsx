// Topics as ONE list (proposal; the owner's model, his yes on 2026-12-23). The section 话题 stands where
// 项目 stands today, on the phone's Workbench tab and in the desktop sidebar: first the topics in no
// Project, by latest movement, then the Projects in their order, each a group of topics. 会话 leaves the
// interface: an existing chat is a topic, with its own Agent's mark; a partner's topic has the partner's
// face. The pages are the shipped ones; the list, its menus and the new topic's chips come from kit/topics
// and stand in the place of the shipped Projects section (PatchedScreen, `replace`).
// The first delivery is the list with the existing chats only (the first-day frames): partners' topics,
// the root rows and the line in a partner's main chat follow. Dragging with the mouse is a later step.
// Not drawn here, because the shipped chat page and Inbox card cannot draw them yet: a partner's topic
// opened (the partner's face before its title, the partner's name on its rows, a composer without a
// model, no Show Page) and its Inbox card (the partner's face with the topic's title).
// Status: `approved` is what the owner held on his phone and said yes to, with the unread rule he asked
// for; the failed mark on a face (phone-small-project) is Product's yes, inside what he decided. Two frames
// stay `proposed` until they are built: the new topic (its header without actions follows from the build,
// he has not seen it) and dragging (a later step).
// The same frames read in English with `--lang en`; the English words are a draft.
import type { ReactNode } from 'react';

import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import { BotFace } from '@/components/workbench/bots/BotFace';
import type { Bot } from '@/lib/bots';

import { frames, type FrameSpec } from '../../frame';
import {
  type GroupView,
  MoveAsk,
  MoveSheet,
  NewTopicWho,
  type PlaceView,
  type RootView,
  SidebarTopics,
  TopicLine,
  TopicSheet,
  TopicsHome,
  TopicsPage,
  TopicsPlus,
  type TopicView,
  UnreadCount,
} from '../../kit/topics';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { botConversationApi, demoBots, demoProjects, inboxRow, message, type WorkbenchFixtures } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { agentsApi } from '../../shell/teamFixtures';
import { agentSays, at, CHAT_ID, chatFixtures, chatPhone, chatRoute, userSays, withChatProviders } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The words (the owner chose 话题 and 项目, Topics and Projects; the move's question is Product's) -----

const words = {
  title: pick('话题', 'Topics'),
  all: (n: number) => pick(`全部 ${n} 个`, `All ${n}`),
  plus: pick('新建', 'New'),
  newTopic: pick('新话题', 'New topic'),
  newProject: pick('新项目', 'New project'),
  menu: { move: pick('移到…', 'Move to…'), rename: pick('重命名', 'Rename'), pin: pick('置顶', 'Pin'), archive: pick('归档', 'Archive') },
  noProject: pick('不放进项目', 'No project'),
  ask: {
    title: (name: string) => pick(`移到「${name}」？`, `Move to ${name}?`),
    text: pick('这个项目的其他成员能看到这个话题，包括以前的内容。', 'Other members of this project will be able to see this topic, including earlier messages.'),
    confirm: pick('移过去', 'Move'),
    cancel: pick('取消', 'Cancel'),
  },
  more: pick('加载更多', 'Load more'),
};
/** The shipped sidebar heading reads 话题 in place of 项目. */
const copy = { 'workbench.projectsLabel': { zh: '话题', en: 'Topics' } };

// ----- The topics -----

const [mainBot, cso, pm] = demoBots;
const HOUR = 60;
const DAY = 24 * HOUR;
const faceOf = (bot: Bot) => ({ name: bot.display_name, avatar: bot.avatar });

interface Seed extends TopicView {
  /** Its Project, or null for the root. */
  home: string | null;
  minutes: number;
}
const partnerTopic = (id: string, bot: Bot, minutes: number, title: string, sentence: string): Seed => ({
  sessionId: id,
  title,
  partner: faceOf(bot),
  sentence,
  movedAt: at(minutes),
  unread: 0,
  home: null,
  minutes,
});
const chat = (id: string, home: string, backend: string, minutes: number, title: string, sentence: string, state?: TopicView['state']): Seed => ({
  sessionId: id,
  title,
  agent: { name: backend, backend },
  sentence,
  movedAt: at(minutes),
  unread: 0,
  state,
  home,
  minutes,
});

/** Partners' topics, in no Project. */
const rootTopics = [
  partnerTopic('ses_topic_pricing', pm, 12, pick('定价页：先出三版', 'Pricing page: three versions first'), pick('三版明早给你，都用真实的套餐数据。', 'Three versions by tomorrow morning, all on the real plans.')),
  partnerTopic('ses_topic_deps', cso, 2 * HOUR, pick('依赖升级周报', 'Weekly dependency report'), pick('两个高危已经修掉，剩一个在等上游发版。', 'Two high-severity issues are fixed; one waits for an upstream release.')),
  partnerTopic('ses_topic_onboarding', pm, 5 * HOUR, pick('新手引导太长', 'Onboarding is too long'), pick('砍到三步了，第二步的文案有两个写法。', 'Cut to three steps. The second one has two wordings.')),
  partnerTopic('ses_topic_release', mainBot, DAY, pick('周五的发布检查', "Friday's release check"), pick('清单过了一遍，只差桌面端的签名。', 'Went through the list; only the Desktop signature is missing.')),
  partnerTopic('ses_topic_logs', cso, DAY + 3 * HOUR, pick('谁能读生产日志', 'Who can read production logs'), pick('现在是四个人，我建议收到两个。', 'Four people today; I suggest two.')),
  partnerTopic('ses_topic_interviews', pm, 2 * DAY, pick('用户访谈整理', 'Interview notes'), pick('八场访谈归成了五个主题。', 'Eight interviews, sorted into five themes.')),
  partnerTopic('ses_topic_backups', mainBot, 3 * DAY, pick('备份放哪', 'Where backups go'), pick('先放本机和一块外置盘。', 'On this Mac and one external disk for now.')),
];

/** Existing chats: each a topic with its own Agent's mark. The first of them is the chat the frames open. */
const chatTitle = pick('移动端交互设计', 'Mobile interaction design');
const chats = [
  chat('ses_avibe_notes', 'proj_avibe', 'vibey', 1, pick('给发布说明配图', 'Pictures for the release notes'), '', 'running'),
  chat('ses_demo_cache', 'proj_avibe', 'vibey', 4, pick('修复中途断缓存', 'Fix the cache break mid-turn'), pick('定位到了：续传时缓存键少了模型名。', 'Found it: the cache key lacks the model name on resume.'), 'running'),
  chat(CHAT_ID, 'proj_avibe', 'vibey', 20, chatTitle, pick('底部标签栏改成五个，中间是主伙伴。', 'Five tabs at the bottom, the main partner in the middle.')),
  chat('ses_demo_pr', 'proj_avibe', 'codex', 40, pick('PR #3073 交付', 'Deliver PR #3073'), pick('CI 全绿，评审还差一轮。', 'CI is green; one review round to go.')),
  chat('ses_demo_inbox', 'proj_avibe', 'claude', 3 * HOUR, pick('收件箱分类设计', 'Inbox sections'), pick('伙伴排第一组，其余按项目分。', 'Partners first, the rest by project.')),
  chat('ses_avibe_update', 'proj_avibe', 'vibey', 6 * HOUR, pick('桌面端自动更新', 'Desktop self-update'), pick('回滚路径测过了，两次都回到旧版本。', 'Rollback tested twice; both returned to the old version.')),
  chat('ses_avibe_voice', 'proj_avibe', 'codex', 9 * HOUR, pick('语音输入的延迟', 'Voice input latency'), pick('首字延迟从 900 毫秒降到 380。', 'First-word delay is down from 900 ms to 380.')),
  chat('ses_avibe_drag', 'proj_avibe', 'vibey', DAY, pick('侧边栏拖拽排序', 'Drag to reorder the sidebar'), pick('拖到边缘会自动滚动了。', 'Dragging to the edge now scrolls.')),
  chat('ses_avibe_search', 'proj_avibe', 'claude', DAY + 4 * HOUR, pick('设置页搜索', 'Search in Settings'), pick('能搜到开关的名字和说明。', 'It finds switches by name and description.')),
  chat('ses_avibe_export', 'proj_avibe', 'vibey', 2 * DAY, pick('导出聊天记录', 'Export a chat'), pick('导出成 Markdown，附件单独一个文件夹。', 'Exports Markdown, attachments in a folder of their own.')),
  chat('ses_avibe_push', 'proj_avibe', 'claude', 3 * DAY, pick('推送通知的文案', 'Push notification copy'), pick('三种长度都写了一版。', 'One version in each of three lengths.')),
  chat('ses_avibe_start', 'proj_avibe', 'codex', 4 * DAY, pick('启动速度', 'Start-up time'), pick('冷启动 2.1 秒，目标是 1.5。', 'Cold start is 2.1 s; the aim is 1.5.')),
  chat('ses_gas', 'proj_chainbot', 'codex', 9, pick('Gas 优化方案', 'Gas optimisation'), pick('批量转账能省三成手续费。', 'Batched transfers save about a third of the fee.'), 'running'),
  chat('ses_audit', 'proj_chainbot', 'claude', 2 * HOUR, pick('合约审计', 'Contract audit'), pick('重入检查过了，剩权限这一项。', 'Re-entrancy is checked; permissions are left.')),
  chat('ses_bridge', 'proj_chainbot', 'vibey', 7 * HOUR, pick('跨链桥风控', 'Bridge risk limits'), pick('单笔上限定在五万。', 'The limit for one transfer is fifty thousand.')),
  chat('ses_oracle', 'proj_chainbot', 'vibey', DAY, pick('预言机延迟排查', 'Oracle delay'), pick('延迟来自第二个数据源。', 'The delay comes from the second data source.'), 'failed'),
  chat('ses_testnet', 'proj_chainbot', 'codex', 2 * DAY, pick('测试网部署', 'Testnet deployment'), pick('三个合约都已部署，地址在说明里。', 'All three contracts are deployed; the addresses are in the notes.')),
  chat('ses_fees', 'proj_chainbot', 'claude', 5 * DAY, pick('手续费模型', 'Fee model'), pick('按交易量分三档。', 'Three tiers by volume.')),
  chat('ses_relay_1', 'proj_relay', 'vibey', 3 * HOUR, pick('中转节点限流', 'Rate limits on relay nodes'), pick('每个节点每分钟六百次。', 'Six hundred a minute for each node.')),
  chat('ses_work_1', 'proj_work', 'vibey', 5 * HOUR, pick('周报整理', 'Weekly report'), pick('这周的三件事已经列好。', 'This week in three items.')),
  chat('ses_work_2', 'proj_work', 'claude', DAY, pick('面试题库', 'Interview questions'), pick('补了十道系统设计题。', 'Ten system-design questions added.')),
  chat('ses_work_3', 'proj_work', 'codex', 2 * DAY, pick('季度 OKR 草稿', 'Quarterly OKR draft'), pick('三个目标，每个两到三条结果。', 'Three objectives, two or three results each.')),
];
/** How many topics each Project holds; the page has loaded only the newest of them. */
const TOTAL: Record<string, number> = { proj_avibe: 48, proj_chainbot: 6, proj_relay: 14, proj_work: 23, proj_article: 3, proj_askill: 2 };
const ROOT_ROWS = 5;
const OPEN_ROWS = 8;

// ----- Unread: counted once, at the nearest place he can see -----

/** An ordinary day: two partners' topics and one chat. */
const calm: Record<string, number> = { ses_topic_pricing: 1, ses_topic_onboarding: 1, ses_demo_pr: 2 };
/** A day with much unread, so that every place a number can stand is seen: behind a row for all, on closed
 *  Projects, and in topics older than the page has loaded. */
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
const busyOlder: Record<string, Record<string, number>> = { proj_avibe: { ses_avibe_older_a: 2, ses_avibe_older_b: 1 } };

interface ListOptions {
  /** The first day: every chat has a Project, nothing stands at the root. */
  firstDay?: boolean;
  open?: string[];
  unread?: Record<string, number>;
  /** Unread in topics the page has not loaded, by Project. */
  older?: Record<string, Record<string, number>>;
  /** A topic he moved: its Session and where it stands now. */
  moved?: [string, string | null];
}
const sum = (rows: TopicView[]) => rows.reduce((n, row) => n + row.unread, 0);
const HERE = '/projects';

function listOf({ firstDay = false, open = [], unread = calm, older = {}, moved }: ListOptions = {}): { root: RootView; groups: GroupView[]; all: Seed[] } {
  const all = [...(firstDay ? [] : rootTopics), ...chats].map((seed) => ({
    ...seed,
    unread: unread[seed.sessionId] ?? 0,
    home: moved && moved[0] === seed.sessionId ? moved[1] : seed.home,
  }));
  const byTime = (a: Seed, b: Seed) => a.minutes - b.minutes;
  const atRoot = all.filter((seed) => seed.home === null).sort(byTime);
  const shownAtRoot = atRoot.slice(0, ROOT_ROWS);
  const groups = demoProjects.map((project) => {
    const own = all.filter((seed) => seed.home === project.id).sort(byTime);
    const isOpen = open.includes(project.id);
    const rows = isOpen ? own.slice(0, OPEN_ROWS) : [];
    const total = sum(own) + Object.values(older[project.id] ?? {}).reduce((n, count) => n + count, 0);
    return {
      id: project.id,
      name: project.display_name,
      total: Math.max(TOTAL[project.id] ?? own.length, own.length),
      unread: total,
      unreadRest: isOpen ? total - sum(rows) : 0,
      open: isOpen,
      rows,
      toggleTo: HERE,
      allTo: HERE,
      newTo: HERE,
    };
  });
  return {
    root: { rows: shownAtRoot, total: atRoot.length, unread: sum(atRoot), unreadRest: sum(atRoot) - sum(shownAtRoot), allTo: HERE },
    groups,
    all,
  };
}

/** What the shell serves beside the page: the Projects, the partners, and the same unread the list shows. */
function shellOf({ firstDay = false, unread = calm, older = {} }: ListOptions = {}, extra: WorkbenchFixtures = {}): WorkbenchFixtures {
  const { all } = listOf({ firstDay, unread });
  const olderCounts = Object.assign({}, ...Object.values(older)) as Record<string, number>;
  const seen = all.filter((seed) => seed.unread > 0);
  return {
    projects: demoProjects,
    bots: demoBots,
    botStatus: {},
    unreadBySession: { ...Object.fromEntries(seen.map((seed) => [seed.sessionId, seed.unread])), ...olderCounts },
    inboxSessions: seen.map((seed) => inboxRow(seed.sessionId, demoProjects.find((project) => project.id === seed.home)?.display_name ?? null, seed.title, seed.sentence, seed.minutes, seed.unread)),
    copy,
    ...extra,
  };
}

const places = (current: string | null): PlaceView[] => [
  { id: null, name: words.noProject, current: current === null, to: HERE },
  ...demoProjects.map((project) => ({ id: project.id, name: project.display_name, current: current === project.id, to: HERE })),
];
const plus = (open = false, compact = false) => (
  <TopicsPlus open={open} to={HERE} topicTo={HERE} projectTo={HERE} label={words.plus} topicLabel={words.newTopic} projectLabel={words.newProject} compact={compact} />
);
const find = (list: { all: Seed[] }, id: string) => list.all.find((seed) => seed.sessionId === id) as Seed;
/** No page waits in a browser for him: the chat page asks on every open. */
const noHandovers = (sessionId: string) => ({ [`/api/sessions/${sessionId}/browser-handovers`]: { handovers: [] } });
/** No saved language, so the shell keeps the frame's (zh or en) rather than adopting zh. */
const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };

// ----- The phone: the shipped Workbench tab, the one list in the place of its Projects section -----

/** The shipped Projects section of the tab (its title and its cards), not the piece that stands in its place. */
const projectsSection = (root: HTMLElement) => root.querySelector('div.max-w-xl.gap-6 > div.flex-col.gap-2:not([data-patch])');
const workbenchTab = phoneShell('/projects', <ProjectsPage />);
const phoneList = (options: ListOptions, over?: (list: ReturnType<typeof listOf>) => ReactNode, plusOpen = false) => () => {
  const list = listOf(options);
  return (
    <PatchedScreen
      patches={[
        {
          key: 'topics',
          find: projectsSection,
          place: 'replace',
          className: 'flex flex-col gap-2',
          node: (
            <>
              <TopicsHome title={words.title} plus={plus(plusOpen)} root={list.root} groups={list.groups} allLabel={words.all} />
              {over?.(list)}
            </>
          ),
        },
      ]}
    >
      {workbenchTab()}
    </PatchedScreen>
  );
};
const phone = (name: string, title: string, height: number, options: ListOptions, over?: (list: ReturnType<typeof listOf>) => ReactNode, plusOpen = false): FrameSpec => ({
  name,
  title,
  width: 390,
  height,
  status: 'approved',
  route: HERE,
  fixtures: workbenchFixtures(anyLanguage, shellOf(options)),
  render: phoneList(options, over, plusOpen),
});

/** All topics of one Project: a page of its own, under the Workbench tab. */
const allOfAvibe = (options: ListOptions) => {
  const list = listOf(options);
  const group = list.groups.find((each) => each.id === 'proj_avibe') as GroupView;
  const rows = list.all.filter((seed) => seed.home === 'proj_avibe').sort((a, b) => a.minutes - b.minutes);
  return phoneShell(HERE, <TopicsPage title={group.name} backTo={HERE} topics={rows} more={group.total > rows.length ? words.more : undefined} moreUnread={group.unread - sum(rows)} />);
};

/** A new topic with a fresh Agent: the shipped chat page, empty. Who answers and the Project it works in
 *  stand above the input; the header carries nothing to visualize or manage before the first message. */
const NEW_ID = 'ses_topic_new';
const composer = (root: HTMLElement) => root.querySelector('[data-composer-root]')?.closest('div.relative.shrink-0') ?? null;
const headerActions = (root: HTMLElement) => root.querySelector('[data-chat-header] div.ml-auto');
const newTopic = () => (
  <PatchedScreen
    patches={[
      {
        key: 'who',
        find: composer,
        place: 'before',
        className: 'mx-3 mb-2',
        node: <NewTopicWho who={{ sessionId: NEW_ID, title: '', agent: { name: 'Vibey', backend: 'vibey' }, sentence: '', movedAt: at(0), unread: 0 }} project={demoProjects[0].display_name} />,
      },
      { key: 'no-header-actions', find: headerActions, place: 'replace', node: null },
    ]}
  >
    {chatPhone()}
  </PatchedScreen>
);

// ----- The desktop: the shipped sidebar, the one list under its section heading -----

const sidebarHeading = (root: HTMLElement) => root.querySelector('button[aria-controls="workbench-project-list"]');
const sidebarAdd = (root: HTMLElement) => sidebarHeading(root)?.nextElementSibling?.lastElementChild ?? null;
const sidebarList = (root: HTMLElement) => root.querySelector('#workbench-project-list');
/** The section remembered as folded, as the sidebar keeps it. */
const folded = { 'avibe.sidebar.sections.v1': JSON.stringify({ projects: false }) };

interface SideOptions extends ListOptions {
  selected?: string;
  plusOpen?: boolean;
  menu?: { sessionId: string; move?: boolean };
  ask?: string;
  drag?: { sessionId: string; over: string };
  folded?: boolean;
}
function sidePatches(options: SideOptions): Patch[] {
  const list = listOf(options);
  const menuOf = options.menu ? find(list, options.menu.sessionId) : undefined;
  const thePlus: Patch = { key: 'plus', find: sidebarAdd, place: 'replace', className: 'flex', node: plus(options.plusOpen, true) };
  // Folded, the shipped heading carries everything unread in the section, and no list stands below it.
  if (options.folded) {
    const total = list.root.unread + list.groups.reduce((n, group) => n + group.unread, 0);
    return [thePlus, { key: 'count', find: sidebarHeading, place: 'append', className: 'ml-2 flex', node: total > 0 ? <UnreadCount value={total} /> : null }];
  }
  return [
    thePlus,
    {
      key: 'topics',
      find: sidebarList,
      place: 'replace',
      className: 'flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto pr-0.5',
      node: (
        <>
          <SidebarTopics
            root={list.root}
            groups={list.groups}
            allLabel={words.all}
            selected={options.selected}
            menu={menuOf ? { sessionId: menuOf.sessionId, words: words.menu, places: options.menu?.move ? places(menuOf.home) : undefined } : undefined}
            drag={options.drag ? { ...options.drag, rootLabel: words.noProject } : undefined}
          />
          {options.ask ? <MoveAsk title={words.ask.title(options.ask)} description={words.ask.text} confirm={words.ask.confirm} cancel={words.ask.cancel} /> : null}
        </>
      ),
    },
  ];
}

/** The sidebar alone. */
const side = (name: string, title: string, height: number, options: SideOptions): FrameSpec => ({
  name,
  title,
  width: 248,
  height,
  status: 'approved',
  fixtures: workbenchFixtures(anyLanguage, shellOf(options, options.folded ? { storage: folded } : {})),
  render: () => (
    <PatchedScreen patches={sidePatches(options)}>
      <SidebarColumn>
        <WorkbenchSidebar />
      </SidebarColumn>
    </PatchedScreen>
  ),
});

/** The whole window, a chat of the first Project open in it. */
const conversation = [
  userSays(pick('底部的标签栏想改一下：主伙伴放中间。', 'I would like to change the tab bar: the main partner in the middle.'), 26),
  agentSays(pick('底部标签栏改成五个，中间是主伙伴。左边收件箱和工作台，右边能力和 Apps；按住中间可以直接说话。', 'Five tabs at the bottom, the main partner in the middle. Inbox and Workbench on the left, Capabilities and Apps on the right; holding the middle one speaks to it.'), 20),
];
const desktop = (name: string, title: string, options: SideOptions, height = 900): FrameSpec => ({
  name,
  title,
  width: 1440,
  height,
  status: 'approved',
  route: chatRoute(),
  fixtures: chatFixtures({ session: { title: chatTitle }, messages: conversation, api: { ...noHandovers(CHAT_ID), ...anyLanguage }, extra: shellOf(options) }),
  render: () => withChatProviders(<PatchedScreen patches={sidePatches({ ...options, selected: CHAT_ID })}><DesktopScreen /></PatchedScreen>),
});

// ----- A partner's main chat: his sentence, the first answer, and under it the one line into the topic -----

const pricing = rootTopics[0];
const mainChat = [
  message(pm.session_id, 'm1', 'user', pick('定价页想改版，先出几版看看。', 'I want to redo the pricing page. A few versions first.'), 16),
  message(pm.session_id, 'm2', 'agent', pick('好，这件事我单独开一个话题来做。三版明早给你，都用真实的套餐数据。', "Good, I'll take this in a topic of its own. Three versions by tomorrow morning, all on the real plans."), 14),
];
const lineUnder = (root: HTMLElement) => root.querySelector('[data-message-id="m2"]');
const mainChatFixtures = workbenchFixtures({ ...agentsApi, ...botConversationApi(pm, demoBots, mainChat), ...noHandovers(pm.session_id), ...anyLanguage }, shellOf());
const partnerMainChat = () => (
  <PatchedScreen
    patches={[
      {
        key: 'line',
        find: lineUnder,
        place: 'after',
        className: 'flex w-full',
        node: <TopicLine topic={pricing} opener={<BotFace avatar={pm.avatar} name={pm.display_name} size={16} inList />} />,
      },
    ]}
  >
    {chatPhone()}
  </PatchedScreen>
);

const AVIBE = ['proj_avibe'];
const aChat = 'ses_demo_pr';

const designFrames = frames([
  // The phone.
  phone('phone', '手机 · 工作台 · 一个列表：不在项目里的话题，然后是项目', 1180, {}),
  phone('phone-first-day', '手机 · 第一天：原有的对话都在项目里，根上什么都没有', 844, { firstDay: true }),
  phone('phone-project-open', '手机 · 同一个项目打开：项目不带数字，数字在话题上；最新 8 个，然后「全部」', 1180, { firstDay: true, open: AVIBE }),
  phone('phone-small-project', '手机 · 小项目打开：没有「全部」那一行；失败的对话在脸上留一个不动的红点', 1080, { firstDay: true, open: ['proj_chainbot'] }),
  phone('phone-unread-closed', '手机 · 未读很多的一天：合着的项目带总数，下面什么都没有；看不见的在「全部」那一行', 1180, { unread: busy, older: busyOlder }),
  phone('phone-unread-open', '手机 · 同一天，项目打开：数字在话题上，其余的在「全部 48 个」那一行', 1180, { firstDay: true, open: AVIBE, unread: busy, older: busyOlder }),
  {
    name: 'phone-all',
    title: '手机 · 一个项目的全部话题：还没加载的未读在「加载更多」上',
    width: 390,
    height: 1000,
    status: 'approved',
    route: HERE,
    fixtures: workbenchFixtures(anyLanguage, shellOf({ firstDay: true, unread: busy, older: busyOlder })),
    render: allOfAvibe({ firstDay: true, unread: busy, older: busyOlder }),
  },
  phone('phone-plus', '手机 · 一个加号：新话题、新项目', 844, {}, undefined, true),
  phone('phone-row-menu', '手机 · 长按一个话题：移到…、重命名、置顶、归档', 844, { firstDay: true, open: AVIBE }, (list) => <TopicSheet topic={find(list, aChat)} words={words.menu} moveTo={HERE} />),
  phone('phone-move', '手机 · 移到…：先是「不放进项目」，然后是项目', 844, { firstDay: true, open: AVIBE }, (list) => <MoveSheet title={words.menu.move} places={places(find(list, aChat).home)} />),
  phone('phone-move-ask', '手机 · 移进别人也能看的项目之前问一次', 844, { firstDay: true, open: AVIBE }, () => (
    <MoveAsk title={words.ask.title('chainbot')} description={words.ask.text} confirm={words.ask.confirm} cancel={words.ask.cancel} />
  )),
  {
    name: 'phone-new-topic',
    title: '手机 · 新话题：谁来回答和它工作的项目在输入框上方；发出第一条之前，标题栏没有可视化和菜单',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(NEW_ID),
    fixtures: chatFixtures({ session: { id: NEW_ID, title: words.newTopic }, api: { ...noHandovers(NEW_ID), ...anyLanguage }, extra: shellOf({ firstDay: true }) }),
    render: newTopic,
  },
  {
    name: 'phone-main-chat-line',
    title: '手机 · 伙伴的主对话（之后的一步）：第一次回答下面，进话题的那一行',
    width: 390,
    height: 844,
    status: 'approved',
    route: chatRoute(pm.session_id),
    fixtures: mainChatFixtures,
    render: partnerMainChat,
  },
  // The desktop.
  desktop('desktop', '桌面 · 侧边栏里的一个列表；正在读的话题是选中的那一行', { open: AVIBE }, 1100),
  desktop('desktop-row-menu', '桌面 · 指针下的 ⋯ 或右键', { firstDay: true, open: AVIBE, menu: { sessionId: aChat } }),
  desktop('desktop-move', '桌面 · 移到…', { firstDay: true, open: AVIBE, menu: { sessionId: aChat, move: true } }),
  desktop('desktop-move-ask', '桌面 · 移进别人也能看的项目之前问一次', { firstDay: true, open: AVIBE, ask: 'chainbot' }),
  desktop('desktop-plus', '桌面 · 一个加号：新话题、新项目', { firstDay: true, open: AVIBE, plusOpen: true }),
  { ...desktop('desktop-drag', '桌面 · 拖动的那一刻（之后的一步）：指针下的项目亮起；根上没有话题时也有地方拖出项目', { firstDay: true, open: ['proj_chainbot'], drag: { sessionId: 'ses_audit', over: 'proj_avibe' } }), status: 'proposed' },
  side('sidebar-first-day', '侧边栏 · 第一天：合着的项目带总数，下面什么都没有', 640, { firstDay: true }),
  side('sidebar-project-open', '侧边栏 · 同一个项目打开：项目不带数字，数字在话题上', 920, { firstDay: true, open: AVIBE }),
  side('sidebar-folded', '侧边栏 · 整段折起：总数在标题上', 420, { folded: true }),
  side('sidebar-unread', '侧边栏 · 未读很多的一天：看不见的在「全部」那一行，合着的项目带总数', 1100, { open: AVIBE, unread: busy, older: busyOlder }),
]);

export default designFrames;
