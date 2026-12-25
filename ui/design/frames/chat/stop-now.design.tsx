// Stopping what a Session is doing: last in the ⋯ of every chat, below its own line, and only while the
// Session works. In a partner's own chat; in a further topic with it, whose menu stands behind the title;
// with an Agent of one task. The send button stays where it is meanwhile. The press is answered at once,
// where the work is told, until the work has ended (then chat/endings/stopped-phone). Every sentence is made up.
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { frames } from '../../frame';
import { botConversationApi, demoBots, demoProjects, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, runningTurn, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const [main] = team;
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf4c';

const openMenu = { click: ['[data-chat-header] >> role=button[name="{t:workbench.sessionActions}"]'] };
const pressed = { click: [...openMenu.click, 'role=button[name="{t:chat.stopNow}"]'] };
const PHONE = { width: 390, height: 844, status: 'proposed' as const, ...openMenu };
const DESKTOP = { width: 1280, height: 800, status: 'proposed' as const, ...openMenu };

const rows = [
  userSays(pick('飞书那边的语音消息丢了，帮我看看', 'Voice messages from Lark get lost. Can you look into it?'), 9),
  agentSays(pick('查到了：语音消息的时长也丢了，不只是文件。', 'Found it: the duration is lost too, not only the file.'), 8, { metadata: { author_backend: 'vibey' } }),
  userSays(pick('先修时长，别的往后放。', 'Fix the duration first; the rest can wait.'), 1),
];
const api = {
  ...agentsApi,
  '/api/config': { ...settingsConfig, language: undefined },
  [`POST /api/sessions/${partner.session_id}/cancel`]: { ok: true },
};
const topic: WorkbenchFixtures = chatFixtures({
  session: {
    id: TOPIC_ID,
    title: pick('飞书语音消息丢失', 'Lost voice messages'),
    visibility: 'topic',
    partner: partner.handle,
    project_id: null,
    agent_name: null,
    agent_backend: null,
    model: null,
  },
  messages: rows,
  turnState: runningTurn,
  api: { ...api, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: { [partner.session_id]: 'running' }, topicList: true },
});
const oneTask: WorkbenchFixtures = chatFixtures({
  messages: rows,
  turnState: runningTurn,
  api,
  extra: { projects: demoProjects, bots: demoBots, topicList: true },
});

const designFrames = frames([
  {
    ...PHONE,
    name: 'partner-phone',
    title: '手机 · 伙伴的主对话：⋯ 里的急停',
    route: '/chat/ses_main',
    fixtures: {
      ...teamFixtures,
      botStatus: { ses_main: 'running' },
      unreadBySession: {},
      api: {
        ...agentsApi,
        ...botConversationApi(main, team, [
          botMessage('ses_main', 'm_ask', 'user', pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 3),
        ], true),
      },
    },
    render: () => <PhoneConversation />,
  },
  { ...PHONE, name: 'topic-phone', title: '手机 · 和伙伴的话题：标题后面的 ⋯', route: chatRoute(TOPIC_ID), fixtures: topic, render: chatPhone },
  { ...PHONE, ...pressed, name: 'topic-stopping-phone', title: '手机 · 同一个话题：点了急停，它还没停下来', route: chatRoute(TOPIC_ID), fixtures: topic, render: chatPhone },
  { ...DESKTOP, name: 'topic-desktop', title: '桌面 · 和伙伴的话题', route: chatRoute(TOPIC_ID), fixtures: topic, render: chatDesktop },
  { ...PHONE, name: 'agent-phone', title: '手机 · 和临时 Agent', route: chatRoute(), fixtures: oneTask, render: chatPhone },
  { ...DESKTOP, name: 'agent-desktop', title: '桌面 · 和临时 Agent', route: chatRoute(), fixtures: oneTask, render: chatDesktop },
]);

export default designFrames;
