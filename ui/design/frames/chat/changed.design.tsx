// The line under a bubble says what is true of that message: that a partner rewrote it (改过), or that a
// person edited it in the context page (已编辑), then when it was sent. The head says who speaks. While a
// change is news to the reader the mark is mint with the unread's dot. Variant A of the owner's choice
// (2026-12-26). 改过, in ink, opens the earlier versions (chat/versions); 已编辑 keeps none, so it is a
// statement in the time's grey. Every sentence is made up.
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

const fixtures = {
  ...chatFixtures({
    session: {
      id: TOPIC_ID,
      title: pick('更新说明', 'Release notes'),
      visibility: 'topic',
      partner: partner.handle,
      project_id: null,
      agent_name: null,
      agent_backend: null,
      model: null,
    },
    messages: [
      { ...userSays(pick('第三张图换成浅色的', 'Use the light one for the third picture'), 40), edited: true },
      agentSays(pick('换完了，七张图都是这一版的。', 'Done. All seven pictures are from this version.'), 38, { ...says, edited: true }),
      userSays(pick('链接点一遍，顺便看看有没有错字', 'Click through the links, and look for typos'), 30),
      agentSays(pick('都点过了，没有坏的；错字改了两处。', 'All of them work. I fixed two typos.'), 28, {
        ...says, revision: 3, revised_at: at(26), read_at: at(25), seen_revision: 3,
      }),
      agentSays(pick('标题我也统一了，和上一版一样的写法。', 'I made the headings match the last version too.'), 27, {
        ...says, revision: 2, revised_at: at(24), read_at: at(23), seen_revision: 2, edited: true,
      }),
      userSays(pick('今天先到这', 'That is it for today'), 20),
      agentSays(pick('好，最后一版放在这里，周一上午发之前我再对一遍。', 'Good. The last version is here; I will check it once more before it goes out on Monday.'), 19, {
        ...says, revision: 2, revised_at: at(4), read_at: at(12), seen_revision: 1,
      }),
    ],
    api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
    extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
  }),
  reviseLatest: true,
};

const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 改过和已编辑：在气泡下面那一行' },
  { ...PHONE, name: 'desktop', title: '桌面 · 同一段对话：时间在指针移上去时才出来，记号一直在', width: 1280, height: 800, render: chatDesktop },
]);

export default designFrames;
