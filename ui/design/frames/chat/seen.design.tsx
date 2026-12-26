// Seen: the eyes on the inner top corner of the last message of his that went out to the model, and on no other.
// A message the partner has not been given yet has none. When it answers they become the answer's face (motion, not
// drawn here). Every sentence is made up.
import { frames } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, at, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf5d';
const says = { metadata: { author_backend: 'vibey' } };

const fixtures = chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages: [
    userSays(pick('第三张图换成浅色的', 'Use the light one for the third picture'), 40),
    agentSays(pick('换完了，七张图都是这一版的。', 'Done. All seven pictures are from this version.'), 38, says),
    { ...userSays(pick('链接点一遍，顺便看看有没有错字', 'Click through the links, and look for typos'), 3), seen_at: at(3) },
    userSays(pick('标题也统一一下', 'And make the headings match'), 1),
  ],
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});

const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 看到了前一条，后一条还没有' },
  { ...PHONE, name: 'desktop', title: '桌面 · 同一段对话', width: 1280, height: 800, render: chatDesktop },
]);

export default designFrames;
