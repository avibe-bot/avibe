// 「没有发出」 in a topic with a partner: his message stands where he wrote it, and under it that it did not go
// out, with the words and buttons of the main chat's row for the same thing (chat/queue-unconfirmed). He
// stopped before the partner had it, or it was refused. And 「这条没有得到回答」, in the same form: the partner had it, and
// the work on it failed. The whole line leads to the card in the main chat, where the reason and "try again" stand, once
// (Product, 2026-12-31). Every sentence is made up.
import { frames } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf4c';

const topicWith = (what: Partial<ReturnType<typeof userSays>>) => chatFixtures({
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
    { ...userSays(pick('先修时长，别的往后放。', 'Fix the duration first; the rest can wait.'), 1), ...what },
  ],
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});

const topic = topicWith({ unsent: true });
const unanswered = topicWith({ unanswered: { session_id: partner.session_id, message_id: 'msg_card' } });

const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 和伙伴的话题：没有发出', fixtures: topic },
  { ...PHONE, name: 'desktop', title: '桌面 · 和伙伴的话题：没有发出', width: 1280, height: 800, fixtures: topic, render: chatDesktop },
  { ...PHONE, name: 'phone-unanswered', title: '手机 · 和伙伴的话题：没有得到回答，点它去主对话看原因', fixtures: unanswered },
  { ...PHONE, name: 'desktop-unanswered', title: '桌面 · 和伙伴的话题：没有得到回答，点它去主对话看原因', width: 1280, height: 800, fixtures: unanswered, render: chatDesktop },
]);

export default designFrames;
