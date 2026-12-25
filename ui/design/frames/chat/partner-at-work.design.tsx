// That a partner is at work is a fact about the partner, not about a message: in a topic with it, it stands
// at the partner's head (the dot of its main chat, and the words under the title), whichever room it works
// for, and the input says so. No bubble at the end, which would promise its next words to this room. Every
// sentence is made up.
import { frames } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf4c';

const topic = (atWork: boolean) => chatFixtures({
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
  messages: [
    userSays(pick('飞书那边的语音消息丢了，帮我看看', 'Voice messages from Lark get lost. Can you look into it?'), 9),
    agentSays(pick('查到了：语音消息的时长也丢了，不只是文件。', 'Found it: the duration is lost too, not only the file.'), 8, { metadata: { author_backend: 'vibey' } }),
    userSays(pick('先修时长，别的往后放。', 'Fix the duration first; the rest can wait.'), 1),
  ],
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: atWork ? { [partner.session_id]: 'running' } : {}, topicList: true },
});

const PHONE = { width: 390, height: 844, status: 'proposed' as const, route: chatRoute(TOPIC_ID), render: chatPhone };

const designFrames = frames([
  { ...PHONE, name: 'topic-phone', title: '手机 · 和伙伴的话题：它在忙', fixtures: topic(true) },
  { ...PHONE, name: 'topic-rest-phone', title: '手机 · 同一个话题：它没在忙', fixtures: topic(false) },
  { ...PHONE, name: 'topic-desktop', title: '桌面 · 和伙伴的话题：它在忙', width: 1280, height: 800, fixtures: topic(true), render: chatDesktop },
]);

export default designFrames;
