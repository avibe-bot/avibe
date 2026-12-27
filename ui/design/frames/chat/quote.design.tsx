// What a partner's message answers stands at its top when something is between the two: quiet words over a hairline,
// a tap goes there. Directly below the question it says nothing. Every sentence is made up.
import { frames } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf5d';
const says = { metadata: { author_backend: 'vibey' } };

const ASKED = userSays(pick('第三张图换成浅色的，其余的也看一眼是不是同一版', 'Use the light one for the third picture, and check that the others are from the same version'), 40);
const PLAN = userSays(pick('那就周一发？', 'So it goes out on Monday?'), 10);
const answers = (text: string, minutesAgo: number, to: typeof ASKED, over: object = {}) => ({
  ...agentSays(text, minutesAgo, says),
  quote: { message_id: to.id, number: 7, author: 'user', author_name: null, at: to.created_at, state: 'ok' as const, text: to.text ?? '', answers: true, ...over },
});

const fixtures = chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages: [
    ASKED,
    userSays(pick('标题也统一一下', 'And make the headings match'), 30),
    agentSays(pick('标题都改好了。', 'The headings match now.'), 28, says),
    answers(pick('第三张换成浅色的了，其余六张本来就是。', 'The third one is the light one now; the other six were already.'), 26, ASKED),
    PLAN,
    answers(pick('可以，周一上午发。', 'Fine, Monday morning it is.'), 8, PLAN),
    answers(pick('那条撤回的我就不管了。', 'I will leave the one you took back.'), 4, ASKED, { state: 'withdrawn', text: undefined }),
  ],
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});

const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 隔着别的才写明在回哪条；已撤回的说已撤回' },
  { ...PHONE, name: 'desktop', title: '桌面 · 同一段对话', width: 1280, height: 800, render: chatDesktop },
]);

export default designFrames;
