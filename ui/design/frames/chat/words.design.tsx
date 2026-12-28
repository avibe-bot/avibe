// An emoji on some words of a partner's message: a pale line under them, the emoji on their upper right corner, nothing
// moves. A tap on either brings the emojis under the words. Every sentence is made up.
import type { MessageMark } from '@/context/ApiContext';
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
const [thumb, heart, laugh, party, done] = AT_HAND;
const on = (text: string, emoji: string, nth = 0): MessageMark => ({ emoji, by: 'user', mine: true, text, nth });
const says = (text: string, minutesAgo: number, marks: MessageMark[], whole?: string) => agentSays(text, minutesAgo, {
  metadata: { author_backend: 'vibey' }, marks, reactions_count: marks.length, ...(whole ? { reactions: [{ emoji: whole, by: 'user' as const, mine: true }] } : {}),
});

const LIST = pick(
  ['**更新说明可以看了，三分钟：** 草稿就在这个话题里，往上翻一点就是。', '', '1. 先看标题。**只留两个字**，别的都删了。', '2. 再看升级提示，放在「**最前面**」，单独一行。',
    '3. 余额那张表只改了**一格**，「多久更新」。改之前是十分钟，现在是五分钟，别的没动。', '4. 最后看结尾那句「这一版就到这里，下一版见」。我想删掉，你说留就留。', '',
    '英文版我照中文的意思重写过，不是逐句翻的。'].join('\n'),
  ['**The release notes are ready, three minutes:** the draft is in this topic, a little further up.', '', '1. The title first. **Only two words**, the rest is gone.',
    '2. Then the note about updating, which stands **at the top**, on a line of its own.', '3. In the table of balances only **one cell** changed, "how often". It was ten minutes, now it is five.',
    '4. Last the closing line, "that is all for now". I would drop it; if you want it, it stays.', '', 'The English one follows the meaning, not the sentences.'].join('\n'),
);
const TABLE = pick(
  ['三处改动，各在哪儿：', '', '| 位置 | 改了什么 |', '| --- | --- |', '| 标题 | 只留「话题」两个字 |', '| 余额那张表 | 更新间隔从十分钟改成五分钟 |', '| 结尾 | 删掉「感谢使用」 |', '',
    '命令行那段没动：`vibe update` 之后跟 `vibe status`。'].join('\n'),
  ['Three changes, and where:', '', '| Where | What |', '| --- | --- |', '| Title | Only the word "Topics" |', '| Table of balances | Every five minutes, not ten |', '| End | "Thank you" is gone |', '',
    'The commands stay: `vibe update`, then `vibe status`.'].join('\n'),
);

const table = says(TABLE, 9, [on(pick('更新间隔从十分钟改成五分钟', 'Every five minutes, not ten'), thumb), on(pick('vibe update 之后跟 vibe status', 'vibe update, then vibe status'), done)], heart);
const read = userSays(pick('好，我一条一条看', 'Fine, I take them one by one'), 7);
const answered = [on(pick('只留两个字', 'Only two words'), done), on(pick('放在「最前面」，单独一行', 'at the top, on a line of its own'), done), on(pick('这一版就到这里，下一版见', 'that is all for now'), thumb)];
// At the corner with the emoji of the whole message, side by side, over the end of a line, on code.
const crowded = [
  on(pick('就在这个话题', 'is in this topic'), laugh), on(pick('先看标题。', 'The title first.'), party), on(pick('只留两个字', 'Only two words'), done),
  on(pick('放在「最前面」，单独一行', 'at the top, on a line of its own'), done), on(pick('「多久更新」', '"how often"'), heart), on(pick('现在是五分钟', 'now it is five'), thumb),
  on(pick('这一版就到这里，下一版见', 'that is all for now'), thumb),
];

const chat = (messages: ReturnType<typeof userSays>[]) => chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages,
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});
const fixtures = chat([table, read, says(LIST, 5, answered)]);
const PHONE = { width: 390, height: 1100, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures };

const designFrames = frames([
  { ...PHONE, name: 'phone', title: '手机 · 四件事答了三件；表格里一格，带代码的一句' },
  { ...PHONE, name: 'bar', title: '手机 · 点这几个字或它的表情', click: ['[data-word-mark] >> nth=2'], wait: 400 },
  { ...PHONE, name: 'crowded', title: '手机 · 挨着的、跨行的、和整条的表情碰在角上的', fixtures: chat([says(LIST, 5, crowded, heart)]) },
  { ...PHONE, name: 'desktop', title: '桌面 · 鼠标停在字上，字和表情一起亮', width: 1280, height: 800, render: chatDesktop, hover: '[data-word-mark] >> nth=2' },
]);

export default designFrames;
