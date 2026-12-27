// Emojis on a message: on the bubble's inner corner, one of each person, a number when there are more. The partner's
// takes the place of the eyes. A tap on a bubble brings the ones at hand above Quote and Copy. Every sentence is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';
import { AT_HAND } from '@/lib/reactionEmojis';

import { frames } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf5e';
const says = { metadata: { author_backend: 'vibey' } };
const [thumb, heart, , party, done] = AT_HAND;
const his = (emoji: string) => ({ emoji, by: 'user' as const, mine: true });
const its = (emoji: string) => ({ emoji, by: 'agent' as const });
const wears = (message: WorkbenchMessage, reactions: WorkbenchMessage['reactions'], over: Partial<WorkbenchMessage> = {}) => ({ ...message, reactions, ...over });

const messages = [
  wears(userSays(pick('封面就用浅色的，周一上午发', 'Take the light cover, and send it on Monday morning'), 40), [its(thumb)]),
  wears(agentSays(pick('七张图都换好了，标题也统一了。', 'All seven pictures are in, and the headings match.'), 30, says), [his(party), { emoji: party, by: 'user' }]),
  wears(agentSays(pick('发之前要不要再给你看一眼？还差两处小改动，一处是第三张图下面的说明，一处是最后一段的语气，都不影响周一发。', 'Shall I show it to you once more before it goes out? Two small things are left, the caption under the third picture and the tone of the last paragraph; neither is in the way of Monday.'), 20, says), [his(done)]),
  wears(userSays(pick('那就这样', 'So be it'), 5), [his(heart)], { seen_at: new Date(Date.parse('2026-11-01T07:56:00Z')).toISOString() }),
];
const fixtures = chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages,
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});
const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };
const PARTNERS = '[data-message-bubble] >> nth=1';

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 你的、它的，多于一个写数字；占满一行的往里收' },
  { ...PHONE, name: 'bar', title: '手机 · 点一下气泡', click: [PARTNERS] },
  { ...PHONE, name: 'more', title: '手机 · 更多表情', click: [PARTNERS, 'role=button[name="{t:chat.react.more}"] >> nth=-1'], wait: 400 },
  { ...PHONE, name: 'desktop', title: '桌面 · 鼠标在旁边找到两个小按钮', width: 1280, height: 800, render: chatDesktop, hover: PARTNERS },
]);

export default designFrames;
