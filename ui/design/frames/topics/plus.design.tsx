// The plus and a partner's topic, drawn by the shipped pages themselves on made-up data. The owner nodded
// to this flow on 2026-12-25: the plus asks with whom, one tap on a face and he is in the topic. The new page
// shows the partner's own model, as every chat with it does (2026-12-26).
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';

import { frames } from '../../frame';
import { demoBots, demoProjects, session, type WorkbenchFixtures } from '../../shell/fixtures';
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
const api = {
  ...agentsApi,
  '/api/config': { ...settingsConfig, language: undefined },
  [`/api/sessions/${partner.session_id}`]: session(partner.session_id, '', partner.display_name, {
    agent_name: partner.agent_name, agent_backend: 'vibey', model: 'claude-opus-5-5', reasoning_effort: 'high',
  }),
};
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

const EMPTY_PARTNER_ID = 'topempty1part';
const EMPTY_TEMP_ID = 'ses_empty_temp';
const emptyPartnerTopic = chatFixtures({
  session: {
    id: EMPTY_PARTNER_ID,
    title: '',
    visibility: 'topic',
    partner: partner.handle,
    project_id: null,
    agent_name: partner.agent_name,
    agent_backend: 'vibey',
    model: 'claude-opus-5-5',
    reasoning_effort: 'high',
    metadata: { partner: partner.handle, opened_empty_by: 'local' },
  },
  messages: [],
  api: { ...api, [`/api/sessions/${EMPTY_PARTNER_ID}/browser-handovers`]: { handovers: [] } },
  extra: shell,
});
const emptyTempTopic = chatFixtures({
  session: {
    id: EMPTY_TEMP_ID,
    title: '',
    visibility: 'foreground',
    project_id: null,
    agent_name: 'vibey',
    agent_backend: 'vibey',
    model: 'claude-opus-5-5',
    reasoning_effort: 'high',
    metadata: { opened_empty_by: 'local' },
  },
  messages: [],
  api: { ...api, [`/api/sessions/${EMPTY_TEMP_ID}/browser-handovers`]: { handovers: [] } },
  extra: shell,
});
const phone = { width: 390, height: 844, status: 'shipped' as const };

const designFrames = frames([
  { name: 'phone-with-whom', title: '手机 · 加号：和谁聊', ...phone, route: '/projects', fixtures: workbenchFixtures(api, shell), click: ['[data-topics-plus]'], render: phoneShell('/projects', <ProjectsPage />) },
  { name: 'phone-new-partner', title: '手机 · 点了头像之后：直接进话题页，头像、⋯ 和展示页都在', ...phone, route: chatRoute(EMPTY_PARTNER_ID), fixtures: emptyPartnerTopic, render: chatPhone },
  { name: 'phone-new-temporary', title: '手机 · 临时 Agent 的空话题：完整对话页，模型就绪', ...phone, route: chatRoute(EMPTY_TEMP_ID), fixtures: emptyTempTopic, render: chatPhone },
  { name: 'phone-partner-topic', title: '手机 · 和伙伴的话题：标题下面是伙伴的名字，回答带按钮', ...phone, route: chatRoute(TOPIC_ID), fixtures: topic(false), render: chatPhone },
  { name: 'phone-partner-busy', title: '手机 · 伙伴正在忙：这里不说，它的工作只在主话题里', ...phone, route: chatRoute(TOPIC_ID), fixtures: topic(true), render: chatPhone },
  {
    name: 'sidebar-with-whom', title: '桌面 · 侧边栏的加号：和谁聊', width: 420, height: 640, status: 'shipped', route: '/',
    fixtures: workbenchFixtures(api, shell),
    click: ['[data-topics-plus]'],
    render: () => <SidebarColumn><WorkbenchSidebar /></SidebarColumn>,
  },
]);

export default designFrames;
