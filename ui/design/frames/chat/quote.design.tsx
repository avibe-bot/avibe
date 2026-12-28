// Pointing at a message. What a partner's answer is about stands at its top when something is between the two: quiet
// words over a hairline, a tap goes there. Directly below the question it says nothing. A quote he chose always stands,
// and `> ` lines in an answer that are his very words can be tapped where they are. A tap on a bubble brings the bar,
// a mouse finds the same beside it, and a whole message he quotes waits above the box. Words he selects go into his
// text at the cursor, and can be tapped in his bubble. Every sentence is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { markWords, placed, type QuotedPassage } from '@/lib/passages';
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

const talk = (messages: WorkbenchMessage[]) => chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages,
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});

const fixtures = talk([
    ASKED,
    userSays(pick('标题也统一一下', 'And make the headings match'), 30),
    agentSays(pick('标题都改好了。', 'The headings match now.'), 28, says),
    answers(pick('第三张换成浅色的了，其余六张本来就是。', 'The third one is the light one now; the other six were already.'), 26, ASKED),
    PLAN,
    answers(pick('可以，周一上午发。', 'Fine, Monday morning it is.'), 8, PLAN),
    answers(pick('那条撤回的我就不管了。', 'I will leave the one you took back.'), 4, ASKED, { state: 'withdrawn', text: undefined }),
  ]);

const REPORT = agentSays(pick('七张图都换好了。\n\n还差两件：标题要不要加日期，封面用浅色还是深色。', 'All seven pictures are in.\n\nTwo things are open: whether the headings carry the date, and whether the cover is light or dark.'), 32, says);
const DARK = pick('封面用浅色还是深色', 'whether the cover is light or dark');
const TITLES = pick('标题要不要加日期', 'whether the headings carry the date');
const marked = (words: string) => markWords(words, isEn ? 'en' : 'zh').marked;
const quoting = (text: string, minutesAgo: number, words: QuotedPassage[]) => ({ ...userSays(text, minutesAgo), passages: placed(text, words) });
const DATE = quoting(
  pick(`${marked(TITLES)}不用，发的那天自然有日期。${marked(DARK)}你先两种都放着。`, `${marked(TITLES)}: no need, the day it goes out says it. ${marked(DARK)}: keep both for now.`), 24,
  [TITLES, DARK].map((text) => ({ message_id: REPORT.id, text })),
);
const COVER = userSays(pick('封面用浅色的。另外周一几点发？', 'The light cover. And at what time on Monday?'), 22);
const both = answers(pick('> 封面用浅色的。\n换好了，深色那版我留着没删。\n\n> 另外周一几点发？\n上午十点，发之前我再给你看一眼。', '> The light cover.\nDone, and I kept the dark one.\n\n> And at what time on Monday?\nAt ten, and you see it once more before.'), 20, COVER, {
  sentences: [0, 3].map((line) => ({ line, lines: 1, text: '', message_id: COVER.id })),
});
const chosen = talk([REPORT, DATE, COVER, both]);
const BEGUN = `${marked(DARK)}${pick('就用浅色的。', ': the light one. ')}`;
const PARTNERS = '[data-message-bubble] >> nth=0';

const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 隔着别的才写明在回哪条；已撤回的说已撤回' },
  { ...PHONE, name: 'desktop', title: '桌面 · 同一段对话', width: 1280, height: 800, render: chatDesktop },
  { ...PHONE, name: 'chosen', title: '手机 · 他把选中的字写进自己的话里；伙伴逐句回，每句都能点', fixtures: chosen },
  { ...PHONE, name: 'bar', title: '手机 · 点一下气泡', fixtures: chosen, click: [PARTNERS] },
  { ...PHONE, name: 'draft', title: '手机 · 整条引用停在输入框上面', fixtures: chosen, click: [PARTNERS, '[data-message-bar] button:has-text("{t:chat.selection.quote}")'] },
  { ...PHONE, name: 'words', title: '手机 · 选中的字进输入框，接着写', fixtures: chosen, click: [{ fill: '[contenteditable="true"]', text: BEGUN }] },
  { ...PHONE, name: 'beside', title: '桌面 · 鼠标在气泡旁边找到同样的', width: 1280, height: 800, render: chatDesktop, fixtures: chosen, hover: PARTNERS },
]);

export default designFrames;
