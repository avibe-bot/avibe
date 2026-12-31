// His own message taken back into the input before the partner has it (the owner, 2026-12-31): one item more in the bar a tap
// on his bubble brings, with a mouse one small button beside it, both only while the instance still holds the message. Taken
// in the same second, one sentence says so. Every sentence is made up.
import { frames } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, runningTurn, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const TOPIC_ID = 'topk7m2x9qf7b';
const partner = demoBots[0];
const says = { metadata: { author_backend: 'vibey' } };

const held = {
  ...userSays(pick('等等，会议改到四点了', 'Wait, the meeting is at four now'), 0, { id: 'u3' }),
  type: null as never, state: 'queued', next_turn: true, seen_at: '2026-11-01T07:59:30.000000Z', seen_waits: true,
};
const fixtures = chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('这一天', 'The day'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages: [
    userSays(pick('今天还剩什么事？', 'What is left for today?'), 9, { id: 'u1' }),
    agentSays(pick('今天还剩两件：下午三点和周航开会，晚上八点前把合同发给小林。', 'Two things are left: the meeting with Zhou Hang at three, and the contract, which goes to Lin before eight.'), 8, { id: 'a1', ...says }),
    userSays(pick('帮我把会议的提纲先列出来', 'Write the outline for the meeting first'), 2, { id: 'u2' }),
  ],
  queued: [held],
  turnState: runningTurn,
  api: {
    ...agentsApi,
    '/api/config': { ...settingsConfig, language: undefined },
    [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] },
    [`DELETE /api/sessions/${TOPIC_ID}/queue/u3`]: { removed: false, taken: true },
  },
  extra: { projects: demoProjects, bots: demoBots, botStatus: { [partner.session_id]: 'running' }, topicList: true },
});

const LAST = `text=${pick('等等，会议改到四点了', 'Wait, the meeting is at four now')}`;
const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };
const DESKTOP = { ...PHONE, width: 1280, height: 800, render: chatDesktop };

const designFrames = frames([
  { ...PHONE, name: 'bar', title: '手机 · 点一下还没被看到的那条：「撤回到输入框」', click: [LAST] },
  { ...PHONE, name: 'bar-small', title: '小手机（320）', width: 320, height: 640, click: [LAST] },
  { ...PHONE, name: 'too-late', title: '手机 · 同一秒被看到了：一句话说明', click: [LAST, '[data-bar-take-back]'], wait: 300 },
  { ...DESKTOP, name: 'desktop', title: '桌面 · 鼠标在旁边找到一个小箭头', hover: LAST },
  { ...DESKTOP, name: 'desktop-bar', title: '桌面 · 点一下气泡', click: [LAST] },
]);

export default designFrames;
