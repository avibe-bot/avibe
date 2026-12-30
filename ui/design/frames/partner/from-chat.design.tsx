// SCRATCH (chat to partner), a proposal, never merged as it is. An ordinary chat becomes a partner and keeps
// its conversation, its memory and its ID. Four moments, each drawn by the shipped pages on made-up data:
// the chat's ⋯ (the new row, and the two reasons why not); the question, which asks for the name alone;
// the first look afterwards (the same chat is the partner's main chat, out of its Project, among the
// partners); and back again (taken out of the partners it is the chat it was, where it was).
// New here, and only here: the row in `useSessionActions`, `BecomePartnerDialog`, one sentence of
// `RemoveBotDialog`, and their words (`bots.fromChat`, `bots.removeConfirm.bodyFromChat`).
// Settled by Product (2026-12-30), for whoever builds it: every sentence stands as written here. The row
// stands only in the chat's own ⋯, not in the menu of a row of the list. The partner's role starts as the
// chat's title, and is the title again when it goes back. A chat hidden to the background may become one, and
// becoming one brings it out. Going back, its Tasks and Watches go on, so the removal dialog does not count
// them for such a partner; with its old Project gone it goes back to the topics that stand in no Project.
import { BecomePartnerDialog, type BecomePartnerStage } from '@/components/workbench/bots/BecomePartnerDialog';
import { RemoveBotDialog } from '@/components/workbench/bots/RemoveBotDialog';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { notePartnerSessions, type Bot } from '@/lib/bots';
import type { TopicPlace, TopicRowData } from '@/lib/topicList/types';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, botConversationApi, demoBots, demoProjects, session, type TopicListFixture, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, fullTeam } from '../../shell/teamFixtures';
import { WhenBotsListed } from '../../shell/WhenBotsListed';
import { agentSays, at, CHAT_ID, chatFixtures, chatPhone, chatRoute, idleTurn, message, userSays, withChatProviders } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The chat, and what it becomes -----

const [, cso, pm] = demoBots;
const HOUR = 60;
const DAY = 24 * HOUR;
const CHAT_TITLE = pick('移动端交互设计', 'Mobile interaction design');
const NAME = pick('设计师', 'Designer');
const PROJECT = demoProjects.find((each) => each.id === 'proj_avibe')!;
/** The partner the chat became: the name he gave, the name's own face, and the chat's title as what it does. */
const designer: Bot = {
  ...bot('designer', NAME, CHAT_TITLE, null),
  session_id: CHAT_ID,
  from_chat: { title: CHAT_TITLE, project_name: PROJECT.display_name },
};
// As the server mints them: `ses_<handle>` would read as a partner's own conversation.
const OTHER_ID = 'sesq4n8c1z7ka';
const OTHER_TITLE = pick('收件箱分类设计', 'Inbox sections');

const said: [who: 'user' | 'agent', text: string, minutesAgo: number][] = [
  ['user', pick('底部的标签栏想改一下：主伙伴放中间。', 'I would like to change the tab bar: the main partner in the middle.'), 3 * DAY],
  ['agent', pick('底部标签栏改成五个，中间是主伙伴。左边收件箱和工作台，右边能力和 Apps；按住中间可以直接说话。', 'Five tabs at the bottom, the main partner in the middle. Inbox and Workbench on the left, Capabilities and Apps on the right; holding the middle one speaks to it.'), 3 * DAY - 2],
  ['user', pick('好。以后手机上的交互都找你，你把定下来的规矩记着。', 'Good. From now on the phone interactions are yours; keep the rules we settle.'), 26],
  ['agent', pick('记下了三条：单手够得着、一屏一件事、返回永远在左上。之后的设计我都按这三条来。', 'Three are kept: within one hand’s reach, one thing a screen, the way back always top left. I design by these from now on.'), 24],
];
/** The same words before and after: nothing is moved. */
const asChat = said.map(([who, text, minutes]) => (who === 'user' ? userSays(text, minutes) : agentSays(text, minutes, { metadata: { author_backend: 'vibey' } })));
const asPartner = said.map(([who, text, minutes], index) =>
  message(who, who === 'user' ? 'user' : 'result', text, minutes, { id: `m_said_${index}`, session_id: CHAT_ID, scope_id: null, ...(who === 'agent' ? { metadata: { author_backend: 'vibey' } } : {}) }));

// ----- The list around it (shipped `TopicRowData`) -----

interface Seed { row: TopicRowData; home: TopicPlace; minutes: number }
const chatTopic = (id: string, home: string, backend: string, minutes: number, title: string, words: string, state?: 'running'): Seed => {
  const iso = at(minutes);
  return {
    home,
    minutes,
    row: {
      ...session(id, home, title, {
        agent_id: `agent_${backend}`, agent_name: backend, agent_backend: backend, agent_variant: backend,
        visibility: 'foreground', agent_status: state ?? 'idle', native_session_id: `native_${id}`, updated_at: iso, last_active_at: iso,
      }),
      partner: null,
      sentence: words ? { text: words, message_id: `msg_${id}`, at: iso } : null,
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
};
const partnerTopic = (id: string, partner: Bot, minutes: number, title: string, words: string, canChat = true): Seed => {
  const iso = at(minutes);
  return {
    home: null,
    minutes,
    row: {
      ...session(id, '', title, {
        scope_id: `avibe::topic::${id}`, project_id: null, agent_id: null, agent_name: null, agent_backend: null, agent_variant: null,
        model: null, reasoning_effort: null, visibility: 'topic', agent_status: 'idle', native_session_id: null, updated_at: iso, last_active_at: iso,
      }),
      partner: partner.handle,
      sentence: { text: words, message_id: `msg_${id}`, at: iso },
      sorted_at: iso,
      capabilities: { can_chat: canChat, can_move: true, can_edit: true },
    },
  };
};

const theChat = chatTopic(CHAT_ID, 'proj_avibe', 'vibey', 24, CHAT_TITLE, said[3][1]);
const others: Seed[] = [
  partnerTopic('ses_topic_pricing', pm, 12, pick('定价页：先出三版', 'Pricing page: three versions first'), pick('三版明早给你，都用真实的套餐数据。', 'Three versions by tomorrow morning, all on the real plans.')),
  partnerTopic('ses_topic_deps', cso, 2 * HOUR, pick('依赖升级周报', 'Weekly dependency report'), pick('两个高危已经修掉，剩一个在等上游发版。', 'Two high-severity issues are fixed; one waits for an upstream release.')),
  chatTopic('ses_avibe_notes', 'proj_avibe', 'vibey', 1, pick('给发布说明配图', 'Pictures for the release notes'), '', 'running'),
  chatTopic('ses_demo_cache', 'proj_avibe', 'vibey', 4, pick('修复中途断缓存', 'Fix the cache break mid-turn'), pick('定位到了：续传时缓存键少了模型名。', 'Found it: the cache key lacks the model name on resume.')),
  chatTopic('ses_demo_pr', 'proj_avibe', 'codex', 40, pick('PR #3073 交付', 'Deliver PR #3073'), pick('CI 全绿，评审还差一轮。', 'CI is green; one review round to go.')),
  chatTopic(OTHER_ID, 'proj_avibe', 'claude', 3 * HOUR, OTHER_TITLE, pick('伙伴排第一组，其余按项目分。', 'Partners first, the rest by project.')),
  chatTopic('ses_avibe_update', 'proj_avibe', 'vibey', 6 * HOUR, pick('桌面端自动更新', 'Desktop self-update'), pick('回滚路径测过了，两次都回到旧版本。', 'Rollback tested twice; both returned to the old version.')),
  chatTopic('ses_gas', 'proj_chainbot', 'codex', 9, pick('Gas 优化方案', 'Gas optimisation'), pick('批量转账能省三成手续费。', 'Batched transfers save about a third of the fee.')),
];
/** What it opened as a partner: further topics, each `top…`. */
const TOPIC_A = 'topd3s1gn3r0a';
const itsTopics = (canChat: boolean): Seed[] => [
  partnerTopic(TOPIC_A, designer, 35, pick('设置页的返回手势', 'The back gesture in Settings'), pick('从左边缘滑回上一页，和系统一样。', 'A swipe from the left edge goes back, as the system does.'), canChat),
  partnerTopic('topd3s1gn3r0b', designer, 5 * HOUR, pick('深色下的卡片', 'Cards in Dark'), pick('卡片比页面亮一档，只留一条边。', 'A card is one step lighter than the page, with one edge.'), canChat),
];

type Stage = 'chat' | 'partner' | 'partner-with-topics' | 'back';
function shell(stage: Stage, more: WorkbenchFixtures = {}): WorkbenchFixtures {
  const isPartner = stage === 'partner' || stage === 'partner-with-topics';
  const all = [
    ...others,
    ...(isPartner ? [] : [theChat]),
    ...(stage === 'partner-with-topics' ? itsTopics(true) : stage === 'back' ? itsTopics(false) : []),
  ].sort((a, b) => a.minutes - b.minutes);
  const byProject: Record<string, TopicRowData[]> = {};
  for (const project of demoProjects) byProject[project.id] = all.filter((each) => each.home === project.id).map((each) => each.row);
  const root = all.filter((each) => each.home === null).map((each) => each.row);
  const topicList: TopicListFixture = { root, rootTotal: root.length, byProject, totalByProject: { proj_avibe: byProject.proj_avibe.length }, open: ['proj_avibe'] };
  return {
    projects: demoProjects,
    bots: isPartner ? [...demoBots, designer] : demoBots,
    botStatus: {},
    topicList,
    unreadBySession: {},
    inboxSessions: [],
    ...more,
  };
}

const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };
const noHandovers = (id: string) => ({ [`/api/sessions/${id}/browser-handovers`]: { handovers: [] } });

/** The ordinary chat, as it stands in its Project. */
const chatOf = (stage: Stage, more: WorkbenchFixtures = {}): WorkbenchFixtures => chatFixtures({
  session: { title: CHAT_TITLE },
  messages: asChat,
  api: { ...agentsApi, ...noHandovers(CHAT_ID), ...anyLanguage },
  extra: shell(stage, more),
});
/** A chat another program runs. */
const otherChat: WorkbenchFixtures = chatFixtures({
  session: { id: OTHER_ID, title: OTHER_TITLE, agent_id: 'agent_claude', agent_name: 'claude', agent_backend: 'claude', agent_variant: 'claude', model: 'claude-opus-5-5' },
  messages: [
    userSays(pick('收件箱怎么分组？', 'How is the Inbox grouped?'), 3 * HOUR + 4),
    agentSays(pick('伙伴排第一组，其余按项目分。', 'Partners first, the rest by project.'), 3 * HOUR, { metadata: { author_backend: 'claude' } }),
  ],
  api: { ...agentsApi, ...noHandovers(OTHER_ID), ...anyLanguage },
  extra: shell('chat'),
});
/** The same conversation as the partner's main chat. */
const partnerOf = (stage: Stage, more: WorkbenchFixtures = {}): WorkbenchFixtures => workbenchFixtures(
  {
    ...agentsApi,
    ...botConversationApi(designer, [...demoBots, designer], asPartner),
    [`/api/sessions/${CHAT_ID}/turn-state`]: idleTurn,
    ...noHandovers(CHAT_ID),
    ...anyLanguage,
  },
  shell(stage, more),
);
/** One of its further topics once it is no partner any more: nobody answers there. */
const leftTopic: WorkbenchFixtures = chatFixtures({
  session: { id: TOPIC_A, title: pick('设置页的返回手势', 'The back gesture in Settings'), visibility: 'topic', partner: designer.handle, project_id: null, agent_name: null, agent_backend: null, model: null },
  messages: [
    userSays(pick('设置里怎么回上一页？', 'How does one go back in Settings?'), 40),
    agentSays(pick('从左边缘滑回上一页，和系统一样。', 'A swipe from the left edge goes back, as the system does.'), 35, { metadata: { author_backend: 'vibey' } }),
  ],
  api: { ...agentsApi, ...noHandovers(TOPIC_A), ...anyLanguage },
  extra: shell('back'),
});

// ----- The frames -----

const PHONE = { width: 390, height: 844 };
const DESK = { width: 1440, height: 900 };
const MENU = '[data-chat-header] >> role=button[name="{t:workbench.sessionActions}"]';
const ROW = 'role=button[name="{t:bots.fromChat.menu}"]';
const FIELD = '[data-become-partner] input';
const CONFIRM = '[data-become-partner] >> role=button[name="{t:bots.fromChat.confirm}"]';

/** What a server's list of partners will tell the page: which conversations are a partner's own. */
const knowing = (fixtures: WorkbenchFixtures) => notePartnerSessions(fixtures.bots ?? []);
const onPhone = (name: string, title: string, fixtures: WorkbenchFixtures, click: FrameStep[] = [], route = chatRoute()): FrameSpec => ({
  name, title, ...PHONE, status: 'proposed', route, fixtures, click: click.length ? click : undefined, wait: click.length ? 400 : undefined,
  render: () => {
    knowing(fixtures);
    return chatPhone();
  },
});
const onDesk = (name: string, title: string, fixtures: WorkbenchFixtures, click: FrameStep[] = []): FrameSpec => ({
  name, title, ...DESK, status: 'proposed', route: chatRoute(), fixtures, click: click.length ? click : undefined, wait: click.length ? 400 : undefined,
  render: () => {
    knowing(fixtures);
    return withChatProviders(<DesktopScreen />);
  },
});
const list = (name: string, title: string, stage: Stage): FrameSpec => {
  const fixtures = workbenchFixtures(anyLanguage, shell(stage));
  const page = phoneShell('/projects', <ProjectsPage />);
  return {
    name, title, width: 390, height: 1000, status: 'proposed', route: '/projects', fixtures,
    render: () => {
      knowing(fixtures);
      return page();
    },
  };
};
/** A question drawn over its chat, in a state only a server brings about. */
const asking = (name: string, title: string, stage: BecomePartnerStage, bots?: Bot[]): FrameSpec => ({
  name, title, ...PHONE, status: 'proposed', route: chatRoute(), fixtures: chatOf('chat', bots ? { bots } : {}),
  render: () => (
    <>
      {chatPhone()}
      <WhenBotsListed>
        <BecomePartnerDialog session={{ id: CHAT_ID, project_id: 'proj_avibe' }} onOpenChange={() => {}} stage={stage} />
      </WhenBotsListed>
    </>
  ),
});
const noCounts = { tasks: 0, watches: 0, stopped_commands: 0, groups: 0, direct: 0, topics: 0 };
const leaving = (name: string, title: string, size: { width: number; height: number }, who: Bot, counts: Partial<typeof noCounts>): FrameSpec => ({
  name, title, ...size, status: 'proposed',
  fixtures: { api: { ...agentsApi, [`/api/bots/${who.handle}/remove-preview`]: { ok: true, counts: { ...noCounts, ...counts } } }, bots: [...demoBots, designer] },
  wait: 700,
  render: () => (
    <WhenBotsListed>
      <RemoveBotDialog bot={who} open onOpenChange={() => {}} />
    </WhenBotsListed>
  ),
});
const became = { toasts: [{ key: 'bots.fromChat.done' as const, values: { name: NAME }, type: 'success' as const }] };
const wentBack = { toasts: [{ key: 'bots.removed' as const, values: { name: NAME }, type: 'success' as const }] };

const designFrames = frames([
  // 1 · The chat's ⋯.
  onPhone('menu-phone', '1 · 手机 · 普通话题的 ⋯：这一组的最后一行是「变成伙伴」', chatOf('chat'), [MENU]),
  onDesk('menu-desktop', '1 · 桌面 · 同一个菜单', chatOf('chat'), [MENU]),
  onPhone('menu-other-phone', '1 · 手机 · 别的程序在跑的话题：这一行还在，指着或点它，说为什么不行', otherChat, [MENU, { hover: ROW }], chatRoute(OTHER_ID)),
  onPhone('menu-full-phone', '1 · 手机 · 伙伴已满 8 位：这一行还在，说的是添加伙伴那里的同一句', chatOf('chat', { bots: fullTeam }), [MENU, { hover: ROW }]),
  // 2 · The question.
  onPhone('ask-phone', '2 · 手机 · 只问名字', chatOf('chat'), [MENU, ROW]),
  onDesk('ask-desktop', '2 · 桌面 · 只问名字', chatOf('chat'), [MENU, ROW]),
  onPhone('ask-typed-phone', '2 · 手机 · 写了名字：头像跟着名字变', chatOf('chat'), [MENU, ROW, { fill: FIELD, text: NAME }]),
  onPhone('ask-empty-phone', '2 · 手机 · 没写名字就点：添加伙伴那里的同一句', chatOf('chat'), [MENU, ROW, CONFIRM]),
  asking('ask-refused-phone', '2 · 手机 · 最后一个位置刚被别处占了：说明原因，不能变', { name: NAME, refused: true }, fullTeam),
  asking('ask-failed-phone', '2 · 手机 · 没有变成', { name: NAME, failed: true }),
  // 3 · The first look afterwards.
  onPhone('after-phone', '3 · 手机 · 还在同一个对话里：顶上是它的头像和名字，说过的都在', partnerOf('partner', became)),
  onDesk('after-desktop', '3 · 桌面 · 侧边栏：伙伴里多了它，项目里少了那一行', partnerOf('partner', became)),
  list('after-list-phone', '3 · 手机 · 工作台：「avibe」里没有那个话题了', 'partner'),
  onPhone('after-menu-phone', '3 · 手机 · 它的 ⋯ 是伙伴的那一个', partnerOf('partner'), [MENU]),
  list('after-topics-phone', '3 · 手机 · 过几天：它开的话题在列表最上面，和别的伙伴一样', 'partner-with-topics'),
  // 4 · Back again.
  leaving('back-ask', '4 · 桌面 · 移出伙伴前确认：它变回原来项目里的那个话题', { width: 1000, height: 560 }, designer, { topics: 2 }),
  leaving('back-ask-phone', '4 · 手机 · 同一句', PHONE, designer, { topics: 2 }),
  leaving('back-ask-gone-phone', '4 · 手机 · 原来的项目已经不在了：它回到不在项目里的话题', PHONE, { ...designer, from_chat: { title: CHAT_TITLE, project_name: null } }, { topics: 2 }),
  leaving('back-ask-shipped', '对照 · 今天的确认（不是从话题变来的伙伴）：一字不动', { width: 1000, height: 560 }, cso, { topics: 3 }),
  onPhone('back-phone', '4 · 手机 · 移出之后：还是那个对话，标题和项目都回来了', chatOf('back', wentBack)),
  onDesk('back-desktop', '4 · 桌面 · 那一行回到「avibe」里', chatOf('back', wentBack)),
  list('back-list-phone', '4 · 手机 · 工作台：它开过的两个话题还在，能看', 'back'),
  onPhone('back-topic-phone', '4 · 手机 · 它开过的话题：能看，没有人回答了', leftTopic, [], chatRoute(TOPIC_A)),
]);

export default designFrames;
