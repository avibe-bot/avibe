// Seen: the eyes on the inner top corner of the last message of his that the instance has, and on no other (owner,
// 2026-12-30: as soon as it is in the system). They come at rest. When the partner takes the message in the pupils go
// round, and again and again after 3 to 10 seconds while it is at it; when it answers they become the answer's face
// (motion, not drawn here). What the partner says before it has taken the message in leaves them where they are. When its
// Turn ends and nothing came of the message, they blink once and are gone. Only a message that has not arrived is pale, has
// none, and says so after a while. Every sentence is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { demoBots, demoProjects, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, at, chatDesktop, chatFixtures, chatPhone, chatRoute, message, runningTurn, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf5d';
const says = { metadata: { author_backend: 'vibey' } };

const LAST = { ...userSays(pick('👍 就是这样', '👍 That is it'), 1), seen_at: at(1) };
const talk = (messages: WorkbenchMessage[], over: Partial<WorkbenchFixtures> = {}, chat: Partial<Parameters<typeof chatFixtures>[0]> = {}) => ({ ...chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages,
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
  ...chat,
}), ...over });

const fixtures = talk([
  userSays(pick('第三张图换成浅色的', 'Use the light one for the third picture'), 40),
  agentSays(pick('换完了，七张图都是这一版的。', 'Done. All seven pictures are from this version.'), 38, says),
  userSays(pick('链接点一遍，顺便看看有没有错字', 'Click through the links, and look for typos'), 3),
  { ...userSays(pick('标题也统一一下', 'And make the headings match'), 2), seen_at: at(2), seen_waits: true },
  agentSays(pick('链接都点过了，没有断的。错字改了两处。', 'All the links work. I fixed two typos.'), 1, says),
]);
/** The partner reads it a moment after the frame opens. */
const read = talk([agentSays(pick('七张图都是这一版的了。', 'All seven pictures are from this version now.'), 4, says), { ...LAST, seen_waits: true }], {
  stream: [{ after: 1500, event: 'message.updated', data: { ...LAST, session_id: TOPIC_ID, seen_at: at(0), seen_read: true } }],
});
/** The Turn is over a moment after the frame opens. */
const quiet = talk([agentSays(pick('七张图都是这一版的了。', 'All seven pictures are from this version now.'), 4, says), LAST], {
  stream: [{ after: 1500, event: 'message.updated', data: { ...LAST, session_id: TOPIC_ID, seen_over: true } }],
});

/** The partner cannot take it in now: it waits in the card, where he can still take it back. */
const card = talk([
  userSays(pick('链接点一遍，顺便看看有没有错字', 'Click through the links, and look for typos'), 3),
  agentSays(pick('在点了，还有四十个。', 'On it, forty to go.'), 2, says),
], {}, {
  queued: [message('user', 'queued', pick('标题也统一一下', 'And make the headings match'), 1, { state: 'queued', seen_at: at(1), seen_waits: true })],
  turnState: runningTurn,
});

const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 眼睛在他最后一条上：伙伴还没读到它，先答了前一条，眼睛不动' },
  { ...PHONE, name: 'read', title: '手机 · 伙伴读到了：眼珠转一圈', fixtures: read },
  { ...PHONE, name: 'card', title: '手机 · 伙伴现在接不了：留在卡片里，眼睛也在', fixtures: card },
  { ...PHONE, name: 'over', title: '手机 · 这一轮结束了、没有回音：眼睛眨一下就走', fixtures: quiet },
  { ...PHONE, name: 'desktop', title: '桌面 · 同一段对话', width: 1280, height: 800, render: chatDesktop },
]);

export default designFrames;
