// The plus and a partner's topic, drawn by the shipped pages themselves on made-up data. The owner nodded
// to this flow on 2026-12-25: the plus asks with whom, one tap on a face and he is in the topic; nothing
// is chosen on the page behind it, and a topic with a partner has no model, no menu and no Show Page.
// The last two are 移到… from inside a chat.
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import { NewTopicPage } from '@/components/workbench/topics/NewTopicPage';
import type { TopicList } from '@/lib/topicList/types';
import { NO_TOPIC_LIST, TopicListContext } from '@/lib/topicList/useTopicList';

import { frames } from '../../frame';
import { demoBots, demoProjects, type WorkbenchFixtures } from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { agentsApi } from '../../shell/teamFixtures';
import { agentSays, chatFixtures, chatPhone, chatRoute, runningTurn, userSays } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const TOPIC_ID = 'topk7m2x9qf4c';
const partner = demoBots[2];
const shell: WorkbenchFixtures = { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true };
const api = { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined } };
const asked = pick('飞书那边的语音消息丢了，帮我看看', 'Voice messages from Lark get lost. Can you look into it?');

const topic = (running: boolean) => chatFixtures({
  session: {
    id: TOPIC_ID,
    title: asked.length > 14 && !isEn ? `${asked.slice(0, 14)}…` : asked,
    visibility: 'topic',
    partner: partner.handle,
    project_id: null,
    agent_name: null,
    agent_backend: null,
    model: null,
  },
  messages: [
    userSays(asked, 3),
    ...(running ? [] : [agentSays(
      pick('好，这件事我接着。先看一眼现状，有结果就写在这里。', "All right, I'm on it. I'll look at where things stand and write here once I know more."),
      1,
      { content: { quick_replies: pick(['好', '先说说你的想法'], ['Good', 'Tell me your idea first']) }, metadata: { author_backend: 'vibey' } },
    )]),
  ],
  turnState: running ? runningTurn : undefined,
  api: { ...api, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: shell,
});

// A chat with a temporary Agent keeps its ⋯; with the list on, 移到… stands in it.
const CHAT_ID = 'sesk7m2x9qf4c';
const chat = () => chatFixtures({
  session: { id: CHAT_ID, title: pick('官网文案改版', 'New copy for the website'), project_id: null },
  messages: [userSays(asked, 3), agentSays(pick('好，我先看一眼现状。', "All right, I'll look at where things stand first."), 1)],
  api: {
    ...api,
    [`/api/sessions/${CHAT_ID}/browser-handovers`]: { handovers: [] },
  },
  extra: shell,
});
// The canvas has no list of its own behind a chat: this one names the places.
const chatWithPlaces = () => (
  <TopicListContext.Provider value={{ ...NO_TOPIC_LIST, projects: demoProjects.map((project) => ({ ...project, total: 0, unread: 0 })) as unknown as TopicList['projects'], projectsLoaded: true }}>
    {chatPhone()}
  </TopicListContext.Provider>
);
const openMenu = 'role=button[name="{t:workbench.sessionActions}"]';

const newTopic = phoneShell('/topics/new', <NewTopicPage />);
const phone = { width: 390, height: 844, status: 'shipped' as const };

const designFrames = frames([
  { name: 'phone-with-whom', title: '手机 · 加号：和谁聊', ...phone, route: '/projects', fixtures: workbenchFixtures(api, shell), click: ['[data-topics-plus]'], render: phoneShell('/projects', <ProjectsPage />) },
  { name: 'phone-new-partner', title: '手机 · 点了头像之后：头像和名字，输入框已经就绪', ...phone, route: `/topics/new?with=${partner.handle}`, fixtures: chatFixtures({ api, extra: shell }), render: newTopic },
  { name: 'phone-new-temporary', title: '手机 · 临时 Agent 的那一页：只有模型在它本来的地方', ...phone, route: '/topics/new', fixtures: chatFixtures({ api, extra: shell }), render: newTopic },
  { name: 'phone-partner-topic', title: '手机 · 和伙伴的话题：标题下面是伙伴的名字，回答带按钮', ...phone, route: chatRoute(TOPIC_ID), fixtures: topic(false), render: chatPhone },
  { name: 'phone-partner-busy', title: '手机 · 伙伴正在忙', ...phone, route: chatRoute(TOPIC_ID), fixtures: topic(true), render: chatPhone },
  { name: 'phone-chat-menu', title: '手机 · 临时 Agent 的话题里：⋯ 里有「移到…」', ...phone, route: chatRoute(CHAT_ID), fixtures: chat(), click: [openMenu], render: chatPhone },
  { name: 'phone-chat-move', title: '手机 · 从话题里移到别处：先是「不放进项目」，然后是项目', ...phone, route: chatRoute(CHAT_ID), fixtures: chat(), click: [openMenu, 'text="{t:topics.menu.move}"'], wait: 600, render: chatWithPlaces },
  {
    name: 'sidebar-with-whom', title: '桌面 · 侧边栏的加号：和谁聊', width: 420, height: 640, status: 'shipped', route: '/',
    fixtures: workbenchFixtures(api, shell),
    click: ['[data-topics-plus]'],
    render: () => <SidebarColumn><WorkbenchSidebar /></SidebarColumn>,
  },
]);

export default designFrames;
