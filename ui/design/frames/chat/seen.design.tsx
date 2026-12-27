// SCRATCH, a prototype to try with a finger (never merged). 「已看到」 on a partner's topic: the shipped chat
// page on made-up data, with one of five signs put onto it by kit/seen-lab. `try` is the page to hold;
// the `film-*` frames hold each sign's motion still at a moment, so that it can be read as pictures.
import { useEffect, useState } from 'react';

import type { WorkbenchMessage } from '@/context/ApiContext';
import { VOICE_MESSAGE_METADATA } from '@/lib/voiceMessage';

import regionUrl from '../../assets/annotation-region.svg';
import { frames, type FrameSpec } from '../../frame';
import { ChangedLayer, ChangedStrip } from '../../kit/changed-lab';
import { type PartnerActs, PointLayer, PointStrip } from '../../kit/point-lab';
import { type ChangedVariant, lab, labTime, type LabState, type Quote, type Reaction, type ReadyMessage, SEEN_VARIANTS, SeenLab, type SeenVariant, type Version, type WordMark } from '../../kit/seen-lab';
import { demoBots, demoProjects, session, type WorkbenchFixtures } from '../../shell/fixtures';
import type { DesignResponder } from '../../shell/network';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { chatDesktop, chatFixtures, chatPhone, chatRoute, idleTurn, message, runningTurn } from './fixtures';

const TOPIC_ID = 'topk7m2x9qf4c';
const partner = demoBots[2];
const shell: WorkbenchFixtures = { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true };
const base = `/api/sessions/${TOPIC_ID}`;

// ----- What was said: he and the partner on a release note, an hour ago -----

const SAID = `
> 帮我写这一版的更新说明
> 先列改了什么，再写
< 这一版有三件事：话题、余额、急停换了位置。我先列提纲。
> 话题放第一条
> 余额那条写短一点
< 提纲放在这里：一、话题；二、余额；三、急停。
> 可以
> 先写话题那段
> 第一段太长了，砍到两句
> 不要「全新」这种词
< 改了，第一段现在两句，四十个字。
> 配图用真实界面，不要示意图
> 浅色深色各一张
> 手机的图放前面
< 图换好了，手机在前，桌面在后。
> 语气平一点，不要感叹号
> 「我们」也去掉
> 标题再短一点
< 标题现在是「话题，和一个伙伴聊一件事」。
> 还是长
> 就叫「话题」
< 好，就叫「话题」。
> 余额那段的数字是测出来的吗
> 没测过的不要写
< 是测的，三台机器各跑了十次。出处我写在后面。
> 出处不用写进正文
> 放脚注
> 急停那条说清楚按钮搬到哪了
< 写了：在每个对话右上角的菜单里，最后一项。
> 加一张图
> 图上不要画箭头
> 英文版也要
> 英文不要太书面
< 英文版我照中文的意思重写，不逐句翻。
> 对
> 英文标题用 Topics
> 伙伴在英文里叫 Bot
< 记下了，英文里统一用 Bot。
> 升级提示那段再看一眼
> 老用户看了会不会以为要重新登录
< 会有这个误会，我加一句「不需要重新登录」。
> 这句放最前面
> 别的都往后
> 结尾不要「感谢使用」
< 结尾删了，现在停在最后一条改动上。
> 整篇多少字
< 中文三百二十字，英文一百九十个词。
> 再砍掉五十字
> 砍形容词
> 不要砍事实
> 数字留着
< 砍到二百七十字，事实和数字都在。
> 发之前给我看最后一版
> 文档站和应用内的要一样
< 两边是同一份，改一处就都改了。
> 好
> 发布时间定周一上午
> 发之前先在测试环境看一眼
< 好，周一发之前我先在测试环境走一遍。
> 截图的版本号要对上
> 旧图都换掉
< 换完了，七张图都是这一版的。
> 链接点一遍
> 坏的告诉我
> 顺便看看有没有错字
< 都点过了，没有坏的；错字改了两处。
> 今天先到这
< 好，最后一版放在这里，周一见。
`.trim().split('\n');

const row = (author: 'user' | 'agent', text: string, extra: Partial<WorkbenchMessage>) =>
  message(author, author === 'user' ? 'user' : 'result', text, 0, {
    session_id: TOPIC_ID,
    ...(author === 'agent' ? { metadata: { author_backend: 'vibey' } } : {}),
    ...extra,
  });
const stamp = (minutesAgo: number) => {
  const when = new Date(Date.now() - minutesAgo * 60_000).toISOString();
  return { created_at: when, updated_at: when, delivered_at: when, read_at: when };
};
/** The conversation of an hour ago: it began two hours ago and ended one hour ago. */
const history = (): WorkbenchMessage[] =>
  SAID.map((line, index) => row(line.startsWith('>') ? 'user' : 'agent', line.slice(2), stamp(118 - (index * 58) / SAID.length)));
const now = () => {
  const when = labTime();
  return { created_at: when, updated_at: when, delivered_at: when, read_at: when };
};
const mine = (text: string, minutesAgo: number, extra: Partial<WorkbenchMessage> = {}) => row('user', text, { ...stamp(minutesAgo), ...extra });

// ----- A conversation whose partner rewrote its messages: the kinds of message a history must hold -----

/** What the partner adds to its last message each time it rewrites it. */
const TAILS = ['图我再核一遍。', '图核过了，七张都对。', '图核过了，七张都对；链接也都能打开。', '图和链接都核过了，周一上午发。', '图和链接都核过了，周一上午十点发。', '图和链接都核过了，周一上午十点发，发之前我告诉你。'];

/** A progress message: a list whose lines get ticked off, twelve versions of it. */
const STEPS = ['列出这一版改了什么', '提纲', '话题那段', '余额那段', '急停那段', '配图，浅色深色各一张', '英文版', '核对链接和版本号'];
const progress = (done: number, more: { pictures?: boolean; docs?: boolean; note?: boolean } = {}) =>
  [
    '更新说明，我按这个顺序做：',
    '',
    ...STEPS.map((step, index) => `- [${index < done ? 'x' : ' '}] ${index === 5 && more.pictures ? '配图，浅色深色各一张，共七张' : step}`),
    ...(more.docs === undefined ? [] : [`- [${more.docs ? 'x' : ' '}] 文档站同步`]),
    ...(more.note ? ['', '都做完了，最后一版在下面。'] : []),
  ].join('\n');
/** Seconds after the first wording; the fifth and sixth are one second apart. */
const PROGRESS: [string, number][] = [
  [progress(0), 0],
  [progress(1), 95],
  [progress(2), 210],
  [progress(3), 340],
  [progress(4), 505],
  [progress(4, { docs: false }), 506],
  [progress(5, { docs: false }), 640],
  [progress(5, { docs: false, pictures: true }), 700],
  [progress(6, { docs: false, pictures: true }), 880],
  [progress(7, { docs: false, pictures: true }), 1010],
  [progress(8, { docs: true, pictures: true }), 1130],
  [progress(8, { docs: true, pictures: true, note: true }), 1190],
];

/** A long message with headings, a table, code and a list: first a paragraph and two cells of the table
 *  change, then one line near its end, below what a phone shows at once. */
const draft = (stop: string, every: string, known: string) =>
  [
    '## 3.2.14 更新说明（草稿）',
    '',
    '### 话题',
    '',
    '「项目」改叫「话题」。一个话题里，你和一个伙伴聊一件事；原来的会话都还在，只是换了个地方。',
    '',
    '### 余额',
    '',
    '| 来源 | 显示什么 | 多久更新 |',
    '| --- | --- | --- |',
    `| 订阅 | 剩余额度和重置时间 | ${every} |`,
    `| 中转 | 余额，按密钥分开 | ${every} |`,
    '| 只给限额的来源 | 最紧的那条限额 | 每次请求后 |',
    '',
    '### 急停',
    '',
    stop,
    '',
    '### 升级',
    '',
    '不需要重新登录，也不需要重新配对手机。命令行用户照旧：',
    '',
    '```bash',
    'vibe update',
    'vibe status',
    '```',
    '',
    '旧版本的链接照样能打开。',
    '',
    '### 已知问题',
    '',
    `- ${known}`,
    '- 关掉实验性里的「话题」开关，界面和上一版完全一样。',
  ].join('\n');
const STOP = { was: '「急停」搬到每个对话右上角的菜单里。', now: '「急停」搬到每个对话右上角的菜单里，最后一项。它只停下这一轮，别的都不变。' };
const KNOWN = { was: '旧版 iOS 应用里看不到话题的入口，更新应用后就有了。', now: '3.2.12 之前的 iOS 应用里看不到话题的入口，更新到 3.2.14 就有了。' };
const DRAFT: [string, number][] = [
  [draft(STOP.was, '每 10 分钟', KNOWN.was), 0],
  [draft(STOP.now, '每 5 分钟', KNOWN.was), 50],
  [draft(STOP.now, '每 5 分钟', KNOWN.now), 95],
];

interface Said {
  who: 'he' | 'it';
  /** Minutes ago. */
  at: number;
  text?: string;
  /** A rewritten message: its wordings, oldest first, each with the seconds after the first. */
  versions?: [string, number][];
  /** The name the strip and the frames find it by. */
  key?: string;
  edited?: boolean;
}
const TALK: Said[] = [
  { who: 'he', at: 110, text: '帮我写这一版的更新说明' },
  { who: 'he', at: 109.5, text: '先列个顺序，做到哪一步让我看得见' },
  { who: 'it', at: 109, key: 'progress', versions: PROGRESS },
  { who: 'he', at: 88, text: '标题再短一点' },
  { who: 'it', at: 87.5, key: 'short', versions: [['标题现在是「话题：和一个伙伴，聊一件事」。', 0], ['标题现在是「话题，和一个伙伴聊一件事」。', 14]] },
  { who: 'he', at: 86, text: '还是长' },
  { who: 'he', at: 85.8, text: '就叫「话题」' },
  { who: 'it', at: 85.5, text: '好，就叫「话题」。' },
  { who: 'he', at: 84, text: '升级提示那段你打算怎么放' },
  {
    who: 'it', at: 83.5, key: 'anew',
    versions: [['升级提示我想放在最后，用一句话带过：这一版改动不大，升级后照常使用即可。', 0], ['「不需要重新登录」放在最前面，单独一行。老用户最怕的是这个，先回答它，别的改动都往后排。', 40]],
  },
  { who: 'he', at: 82, text: '对，就这么放' },
  { who: 'he', at: 81.5, text: '草稿整篇发我' },
  { who: 'it', at: 80, key: 'long', versions: DRAFT },
  { who: 'he', at: 76, text: '可以' },
  { who: 'he', at: 75, text: '截图换了吗' },
  { who: 'it', at: 74.5, key: 'edited', edited: true, text: '换完了，七张图都是这一版的。' },
  { who: 'he', at: 73, edited: true, text: '发之前给我看最后一版' },
  { who: 'he', at: 62, text: '今天先到这' },
  // Rewritten twenty minutes ago, after he had read it: news to him when he opens the topic.
  { who: 'it', at: 61, key: 'last', versions: [['好，最后一版放在这里，周一见。', 0], ['好，最后一版放在这里，周一上午发之前我再对一遍。', 41 * 60]] },
];
const CASES = [
  { key: 'progress', label: '进度' },
  { key: 'short', label: '短句' },
  { key: 'anew', label: '重写' },
  { key: 'long', label: '长文' },
  { key: 'edited', label: '已编辑' },
  { key: 'last', label: '最新' },
];

function changedHistory(): { messages: WorkbenchMessage[]; versions: Record<string, Version[]>; cases: Record<string, string> } {
  const versions: Record<string, Version[]> = {};
  const cases: Record<string, string> = {};
  const after = (iso: string, seconds: number) => new Date(new Date(iso).getTime() + seconds * 1000).toISOString();
  const messages = TALK.map((said, index) => {
    const times = stamp(said.at);
    if (said.who === 'he') return row('user', said.text ?? '', { ...times, ...(said.edited ? { edited: true } : {}) });
    const all = said.versions ?? [[said.text ?? '', 0]];
    const made = row('agent', all[all.length - 1][0], { ...times, ...(said.edited ? { edited: true } : {}) });
    if (said.key) cases[made.id] = said.key;
    if (all.length < 2) return made;
    versions[made.id] = all.map(([text, seconds]) => ({ text, at: after(times.created_at, seconds) }));
    const at = versions[made.id][all.length - 1].at;
    // The last one he had read before it was rewritten; every other wording has been on his screen.
    const last = index === TALK.length - 1;
    return { ...made, revision: all.length, revised_at: at, updated_at: at, read_at: last ? after(times.created_at, 20) : after(at, 5), seen_revision: last ? 1 : all.length };
  });
  return { messages, versions, cases };
}

// ----- A conversation in which messages point at messages: reactions, quotes, and the eyes -----

/** A message that lists four things, three of them answered with an emoji on their words. The words here are a
 *  stand-in; the page he holds is given the partner's own list by its address (`?four=`), which stays out of
 *  this repository. */
interface Listed {
  text: string;
  marks: { words: string; emoji: string }[];
}
const FOUR_STAND_IN: Listed = {
  text: [
    '**更新说明可以看了，三分钟：** 草稿就在这个话题里，往上翻一点就是。',
    '',
    '1. 先看标题。**只留两个字**，别的都删了。',
    '2. 再看升级提示，放在「**最前面**」，单独一行。',
    '3. 余额那张表只改了**一格**，「多久更新」。改之前是十分钟，现在是五分钟，别的没动。',
    '4. 最后看结尾那句「这一版就到这里，下一版见」。我想删掉，你说留就留。',
    '',
    '英文版我照中文的意思重写过，不是逐句翻的。',
  ].join('\n'),
  marks: [
    { words: '只留两个字', emoji: '✅' },
    { words: '放在「最前面」，单独一行', emoji: '✅' },
    { words: '这一版就到这里，下一版见', emoji: '👍' },
  ],
};
function listed(): Listed {
  try {
    const given = JSON.parse(new URLSearchParams(window.location.search).get('four') ?? 'null') as Listed | null;
    if (given && typeof given.text === 'string' && Array.isArray(given.marks)) return given;
  } catch {
    // Not readable: the stand-in.
  }
  return FOUR_STAND_IN;
}
/** A table, and words with code in them: an emoji on a cell, one on a sentence, and one on the whole message. */
const TABLE: Listed = {
  text: [
    '三处改动，各在哪儿：',
    '',
    '| 位置 | 改了什么 |',
    '| --- | --- |',
    '| 标题 | 只留「话题」两个字 |',
    '| 余额那张表 | 更新间隔从十分钟改成五分钟 |',
    '| 结尾 | 删掉「感谢使用」 |',
    '',
    '命令行那段没动：`vibe update` 之后跟 `vibe status`。',
  ].join('\n'),
  marks: [
    { words: '更新间隔从十分钟改成五分钟', emoji: '👍' },
    { words: 'vibe update 之后跟 vibe status', emoji: '✅' },
  ],
};
const seeded = (list: Listed): WordMark[] => list.marks.map((each) => ({ start: -1, length: 0, words: each.words, emoji: each.emoji }));

function pointHistory(): {
  messages: WorkbenchMessage[];
  versions: Record<string, Version[]>;
  cases: Record<string, string>;
  reactions: Record<string, Reaction[]>;
  marks: Record<string, WordMark[]>;
} {
  const base = history();
  const versions: Record<string, Version[]> = {};
  const cases: Record<string, string> = {};
  const reactions: Record<string, Reaction[]> = {};
  const marks: Record<string, WordMark[]> = {};
  const rows: WorkbenchMessage[] = [...base];
  const said = (author: 'user' | 'agent', at: number, text: string, extra: Record<string, unknown> = {}) => {
    const made = row(author, text, { ...stamp(at), ...extra } as Partial<WorkbenchMessage>);
    rows.push(made);
    return made;
  };
  const quote = (to: WorkbenchMessage, sentence: string | null, extra: Partial<Quote> = {}): Quote => ({
    message_id: to.id,
    author: to.author === 'user' ? 'user' : 'agent',
    text: sentence ?? (to.text ?? '').split('\n')[0],
    state: 'ok',
    ...(sentence ? { sentence: true } : {}),
    ...extra,
  });
  const first = base[0];
  const measured = base.find((each) => each.text?.startsWith('是测的'))!;
  const today = base.find((each) => each.text === '今天先到这')!;
  // The partner's and another reader's on one message of his.
  reactions[today.id] = [{ emoji: '👍', by: 'it' }, { emoji: '🎉', by: 'other' }];

  said('user', 14, '英文版的标题定了吗');
  const title = said('agent', 13.5, '定了，叫 Topics。');
  reactions[title.id] = [{ emoji: '👍', by: 'he' }];
  const shot = said('user', 12, '', picture);
  reactions[shot.id] = [{ emoji: '👍', by: 'it' }];
  said('agent', 11.5, '收到，放在第一屏。');
  const long = said('user', 10, LONG);
  // Rewritten before he answered: the mark under it, and his heart on it.
  const was = stamp(9).created_at;
  const now = stamp(8.7).created_at;
  const upgrade = said('agent', 9, '升级提示改好了，一百四十字，放在最前面。', { revision: 2, revised_at: now, updated_at: now, read_at: stamp(8.6).created_at, seen_revision: 2 });
  versions[upgrade.id] = [{ text: '升级提示改好了，一百六十字。', at: was }, { text: upgrade.text ?? '', at: now }];
  reactions[upgrade.id] = [{ emoji: '❤️', by: 'he' }];
  cases[upgrade.id] = 'react';
  // He picked the words before it was rewritten: his quote keeps them as they stood.
  said('user', 8.5, '这句可以', { quote: quote(upgrade, '一百六十字', { changed: true }) });
  const ok = said('user', 8, '好');
  reactions[ok.id] = [{ emoji: '👍', by: 'it' }];
  const kept = said('agent', 7, '这句我照你的写。', { quote: quote(long, '不需要重新登录，也不需要重新配对手机') });
  cases[kept.id] = 'quote';
  said('user', 6, '这个数再核一遍', { quote: quote(measured, '三台机器各跑了十次') });
  const again = said('agent', 5.5, '核过了，还是十次。');
  reactions[again.id] = [{ emoji: '👍', by: 'he' }, { emoji: '👍', by: 'other' }];
  said('agent', 5, '图我换成浅色那张了。', { quote: quote(shot, null, { text: '', kind: 'image' }) });
  const gone = said('agent', 4.5, '', { withdrawn: true, revision: 2, revised_at: stamp(4.3).created_at, updated_at: stamp(4.3).created_at });
  said('user', 4, '刚才那条怎么撤了', { quote: { message_id: gone.id, author: 'agent', text: '', state: 'withdrawn' } });
  said('agent', 3.5, '说错了一个数，改好再发。');
  said('user', 3, '最开始那条再看一眼', { quote: quote(first, null) });
  const order = said('agent', 2.5, '看了，顺序没变：先列改了什么，再写。');
  reactions[order.id] = [{ emoji: '👍', by: 'he' }, { emoji: '❤️', by: 'other' }];
  said('user', 1, '发之前再提醒我一下');
  // His emoji on words: on a table cell and on a sentence with code in it, with one on the whole message besides.
  const table = said('agent', 0.9, TABLE.text);
  marks[table.id] = seeded(TABLE);
  reactions[table.id] = [{ emoji: '❤️', by: 'he' }];
  cases[table.id] = 'table';
  said('user', 0.7, '好，我一条一条看');
  // Four things listed, three answered: which one is open?
  const four = listed();
  const list = said('agent', 0.5, four.text);
  marks[list.id] = seeded(four);
  cases[list.id] = 'four';
  return { messages: rows, versions, cases, reactions, marks };
}
const POINT_OWN = ['标题再短一点', '好', '这段放最前面，别的往后排，字数不要超', '发之前给我看一眼', '英文版也照这个改'];
const POINT_ANSWERS = ['好，先不发。', '收到，我改完放在这里。', '明白，按第一版来。', '这句我改了，你再看一眼。'];
const pointActs: PartnerActs = {
  answers: POINT_ANSWERS,
  // A message of his that is not the last one: something then stands between it and the answer.
  older: () => {
    const his = lab.get().messages.filter((each) => each.author === 'user' && (each.text ?? '') !== '');
    const to = his[his.length - 3] ?? his[0];
    return to ? { id: to.id } : null;
  },
  // Words picked from one of his recent messages: its longest clause.
  sentence: () => {
    const his = lab.get().messages.filter((each) => each.author === 'user').slice(-6);
    const to = [...his].sort((a, b) => (b.text ?? '').length - (a.text ?? '').length)[0];
    const clause = (to?.text ?? '').split(/[，。；：,.;:]/).map((each) => each.trim()).sort((a, b) => b.length - a.length)[0];
    return to && clause ? { id: to.id, text: clause } : null;
  },
};
const SIGHTS = [
  { key: 'four', label: '四条' },
  { key: 'table', label: '表格' },
];

// ----- What he can send with one tap -----

const LONG =
  '升级提示那段我想这样写：这一版把「项目」改叫「话题」，原来的会话都还在，只是换了个地方；不需要重新登录，也不需要重新配对手机；伙伴的主对话还在它的头像下面，新开的话题在工作台的列表里。旧版本的链接照样能打开。关掉实验性里的「话题」开关，界面和上一版完全一样。这段放在更新说明最前面，别的改动都往后排，控制在一百五十字以内，你先改一版给我看。';
const picture = { content: { attachments: [{ url: '/api/media/tok_seen_picture', name: 'release-note.png', mime: 'image/png', kind: 'image', width: 640, height: 300 }] } };
const READY: ReadyMessage[] = [
  { label: '短', texts: ['等一下，先别发'] },
  { label: '三条', texts: ['等一下', '我想了想', '还是按第一版来'] },
  { label: '语音', texts: ['周一发之前再提醒我一下'], extra: { metadata: VOICE_MESSAGE_METADATA } },
  { label: '图片', texts: ['配图用这张'], extra: picture },
  { label: '长', texts: [LONG] },
];
const ANSWERS = ['好，先不发。', '收到，我改完放在这里。', '明白，按第一版来。', '好，周一发之前我提醒你。'];

// ----- The page's reads and its send, answered by the lab -----

const api = {
  ...agentsApi,
  '/api/config': { ...settingsConfig, language: undefined },
  [`/api/sessions/${partner.session_id}`]: session(partner.session_id, '', partner.display_name, {
    agent_name: partner.agent_name, agent_backend: 'vibey', model: 'claude-opus-5-5', reasoning_effort: 'high',
  }),
};
const turn = () => (lab.turnRunning() ? runningTurn : idleTurn);
const pageOf: DesignResponder = ({ url }) => {
  const all = lab.get().messages;
  const after = url.searchParams.get('after_id');
  const before = url.searchParams.get('before_id');
  if (after) return { messages: all.slice(all.findIndex((each) => each.id === after) + 1), next_after_id: null, next_before_id: null };
  if (before) return { messages: all.slice(0, Math.max(0, all.findIndex((each) => each.id === before))), next_after_id: null, next_before_id: null };
  return { messages: all, next_after_id: null, next_before_id: null };
};
function fixtures(): WorkbenchFixtures {
  const drawn = chatFixtures({
    session: { id: TOPIC_ID, title: '更新说明', visibility: 'topic', partner: partner.handle, project_id: null, agent_name: null, agent_backend: null, model: null },
    messages: [],
    api: { ...api, [`${base}/browser-handovers`]: { handovers: [] } },
    extra: shell,
  });
  const bootstrap = drawn.api?.[`${base}/bootstrap`] as Record<string, unknown>;
  return {
    ...drawn,
    api: {
      ...drawn.api,
      [`${base}/bootstrap`]: () => ({ ...bootstrap, messages: lab.get().messages, turn_state: turn() }),
      [`${base}/turn-state`]: () => turn(),
      [`${base}/messages`]: pageOf,
      [`POST ${base}/messages`]: ((request) => lab.post(request.body)) as DesignResponder,
      [`${base}/queue`]: { queued: [] },
      '/api/media/tok_seen_picture': regionUrl,
    },
  };
}

// ----- The frames -----

interface Opening {
  variant: SeenVariant;
  /** The conversation in which messages point at messages; the lab's own seen signs are off. */
  point?: boolean;
  /** Where his emoji on words stands. Not given: as the address says (`?form=a`, `?form=b`), else on the corner. */
  form?: LabState['form'];
  /** The conversation with its changed messages, and which mark they carry. */
  changed?: ChangedVariant;
  busy?: boolean;
  /** His messages after the history: `seen` false waits for the partner. */
  tail?: { text: string; seen: boolean; extra?: Partial<WorkbenchMessage> }[];
  answers?: string[];
}
let begun = false;
function begin(opening: Opening) {
  if (begun) return;
  begun = true;
  // A page to hold shows today's date under a message, as his own does: the real clock runs again.
  const real = Object.getPrototypeOf(Date) as DateConstructor;
  if (typeof real?.now === 'function') globalThis.Date = real;
  const tail = (opening.tail ?? []).map((each, index, all) => ({ row: mine(each.text, (all.length - index) * 0.4, each.extra), seen: each.seen }));
  const past = opening.point
    ? pointHistory()
    : opening.changed
      ? { ...changedHistory(), reactions: {}, marks: {} }
      : { messages: history(), versions: {}, cases: {}, reactions: {}, marks: {} };
  lab.begin({
    sessionId: TOPIC_ID,
    messages: [...past.messages, ...tail.map((each) => each.row)],
    unseen: tail.filter((each) => !each.seen).map((each) => each.row.id),
    variant: opening.variant,
    signs: !opening.point,
    reactions: past.reactions,
    marks: past.marks,
    form: opening.form ?? ({ a: 'inline', b: 'edge' } as const)[asked.get('form') ?? ''] ?? 'corner',
    eyes: asked.get('eyes') === 'drawn' ? 'drawn' : 'noto',
    changed: opening.changed,
    versions: past.versions,
    cases: past.cases,
    tails: TAILS,
    busy: opening.busy,
    answers: opening.answers ?? [],
    makeUser: (text, extra) => row('user', text, { ...now(), ...extra }),
    makeAgent: (text) => row('agent', text, now()),
  });
}

/** The shipped page: the phone's shell below the desktop breakpoint, the desktop's content column above it. */
function Page() {
  const [wide, setWide] = useState(() => window.matchMedia('(min-width: 768px)').matches);
  useEffect(() => {
    const query = window.matchMedia('(min-width: 768px)');
    const on = () => setWide(query.matches);
    query.addEventListener('change', on);
    return () => query.removeEventListener('change', on);
  }, []);
  return wide ? chatDesktop() : chatPhone();
}

const who = { name: partner.display_name, avatar: partner.avatar };
const asked = new URLSearchParams(typeof window === 'undefined' ? '' : window.location.search);
const isVariant = (value: string | null): value is SeenVariant => SEEN_VARIANTS.some((each) => each.id === value);
const drawn = fixtures();
const common = { status: 'proposed' as const, route: chatRoute(TOPIC_ID), fixtures: drawn };
/** The same page with the shipped rewritten-message parts on (the stamp after the name, the line at the bubble's foot). */
const revising = { ...common, fixtures: { ...drawn, reviseLatest: true } as WorkbenchFixtures };
const phone = { width: 390, height: 844 };
const NAME: Record<SeenVariant, string> = { emoji: '👀', tick: '对勾', face: '头像', bubble: '气泡', eyes: '眼睛' };

const film = (variant: SeenVariant, at: number | null): FrameSpec => ({
  ...common,
  ...phone,
  name: `film-${variant}-${at ?? 'rest'}`,
  title: `${NAME[variant]} · 看到的那一刻${at === null ? '之后，停下来的样子' : `，第 ${at} 毫秒`}`,
  wait: at === null ? 2800 : 1200,
  render: () => {
    begin({ variant, tail: [{ text: '等一下，先别发', seen: true }, { text: '标题我再想想', seen: false }] });
    return <SeenLab partner={who} film={{ at }} asTouch><Page /></SeenLab>;
  },
});
const faceAnswer = (at: number | null): FrameSpec => ({
  ...common,
  ...phone,
  name: `film-face-answer-${at ?? 'rest'}`,
  title: `头像 · 它回答了：小头像变成回答的头像${at === null ? '，停下来的样子' : `，第 ${at} 毫秒`}`,
  wait: at === null ? 2800 : 1400,
  render: () => {
    begin({ variant: 'face', tail: [{ text: '等一下，先别发', seen: true }] });
    return <SeenLab partner={who} film={{ at, answer: ANSWERS[0] }} asTouch><Page /></SeenLab>;
  },
});
/** Never answered, and at rest: three messages of his at the end, a spoken one and a picture among them. */
const rest = (variant: SeenVariant, size: { width: number; height: number }, name: string): FrameSpec => ({
  ...common,
  ...size,
  name: `${name}-${variant}`,
  title: `${NAME[variant]} · 它没有回答：一小时前的对话，和末尾他自己的三条`,
  wait: 600,
  render: () => {
    begin({
      variant,
      tail: [
        { text: '周一发之前再提醒我一下', seen: true, extra: { metadata: VOICE_MESSAGE_METADATA } },
        { text: '配图用这张', seen: true, extra: picture },
        { text: '还是按第一版来', seen: true },
      ],
    });
    return <SeenLab partner={who} film={{ at: null }} asTouch={size.width < 768}><Page /></SeenLab>;
  },
});

const OWN = '好，就这样';
const changedPage = (touch: boolean) => (
  <SeenLab partner={who} film={{ at: null }} asTouch={touch}>
    <Page />
    <ChangedLayer />
  </SeenLab>
);
const CASE_NAME: Record<string, string> = { progress: '进度消息，十二版', short: '一句话', anew: '几乎全部重写', long: '长文：标题、表格、代码', last: '最新一条，他读过之后改的' };
/** The sheet a tap on 「改过」 opens, on one kind of message; `back`: that many versions earlier. */
const sheet = (key: string, back = 0, size: { width: number; height: number } = phone): FrameSpec => ({
  ...revising,
  ...size,
  name: `changed-sheet-${key}${back ? `-back${back}` : ''}${size.width < 768 ? '' : '-desk'}`,
  title: `改过 · 点开看每一版 · ${CASE_NAME[key]}${back ? `，往回 ${back} 版` : '，停在最新一版'}`,
  wait: 500,
  click: [`[data-changed-mark="${key}"]`, ...Array.from({ length: back }, () => '[data-history-older]')],
  render: () => {
    begin({ variant: 'face', changed: 'line' });
    return changedPage(size.width < 768);
  },
});

const MOMENTS = [60, 140, 220, 300, 380, null];
const designFrames = frames([
  {
    ...common,
    ...phone,
    name: 'try',
    title: '拿在手里试：上面换方案，发一条，看它什么时候被看到',
    render: () => {
      const variant = asked.get('v');
      begin({ variant: isVariant(variant) ? variant : 'emoji', busy: asked.get('busy') === '1', answers: ANSWERS });
      return <SeenLab partner={who} ready={READY} asTouch={asked.get('touch') === '1'}><Page /></SeenLab>;
    },
  },
  ...SEEN_VARIANTS.flatMap((each) => MOMENTS.map((at) => film(each.id, at))),
  ...[80, 170, 260, 330, null].map(faceAnswer),
  ...SEEN_VARIANTS.map((each) => rest(each.id, { width: 390, height: 1100 }, 'history')),
  ...SEEN_VARIANTS.map((each) => rest(each.id, { width: 1280, height: 800 }, 'desk')),
  {
    ...revising,
    ...phone,
    name: 'changed-try',
    title: '改过，拿在手里试：点「改过」看每一版；让它改一次、连改五次、开着的时候改',
    render: () => {
      const variant = asked.get('v');
      begin({ variant: isVariant(variant) ? variant : 'face', changed: 'line', answers: ANSWERS });
      return (
        <SeenLab partner={who} strip={<ChangedStrip own={OWN} cases={CASES} />} asTouch={asked.get('touch') === '1'}>
          <Page />
          <ChangedLayer />
        </SeenLab>
      );
    },
  },
  {
    ...revising,
    ...phone,
    name: 'changed-rest',
    title: '改过 · 停着的样子：标记在气泡下面那一行，先标记，后时间',
    wait: 600,
    render: () => {
      begin({ variant: 'face', changed: 'line' });
      return changedPage(true);
    },
  },
  sheet('last'),
  sheet('short'),
  sheet('short', 1),
  sheet('anew'),
  sheet('progress'),
  sheet('progress', 4),
  sheet('progress', 6),
  sheet('progress', 11),
  sheet('long'),
  sheet('long', 1),
  sheet('long', 0, { width: 1280, height: 800 }),
  sheet('progress', 0, { width: 1280, height: 800 }),
  {
    ...revising,
    ...phone,
    name: 'point-try',
    title: '指向一条消息，拿在手里试：眼睛、表态、引用，和落在几个字上的表情（A 行内 / B 边上）',
    render: () => {
      begin({ variant: 'emoji', point: true, changed: 'line' });
      return (
        <SeenLab partner={who} strip={<PointStrip own={POINT_OWN} acts={pointActs} sights={SIGHTS} />} asTouch={asked.get('touch') === '1'}>
          <Page />
          <ChangedLayer />
          <PointLayer partner={who} />
        </SeenLab>
      );
    },
  },
  ...[phone, { width: 1280, height: 800 }].map((size): FrameSpec => ({
    ...revising,
    ...size,
    name: size.width < 768 ? 'point-rest' : 'point-rest-desk',
    title: '指向一条消息 · 停着的样子：末尾这一屏',
    wait: 600,
    render: () => {
      begin({ variant: 'emoji', point: true, changed: 'line' });
      return (
        <SeenLab partner={who} film={{ at: null }} asTouch={size.width < 768}>
          <Page />
          <ChangedLayer />
          <PointLayer partner={who} />
        </SeenLab>
      );
    },
  })),
  // His emoji on some words, at rest, in its three forms: the list of four at the end of the conversation
  // (three answered, which one is open?), and a taller page that also shows the table above it.
  ...(['corner', 'inline', 'edge'] as const).flatMap((form) =>
    [
      { name: '', size: phone },
      { name: '-tall', size: { width: 390, height: 1320 } },
      { name: '-desk', size: { width: 1280, height: 800 } },
    ].map(({ name, size }): FrameSpec => ({
      ...revising,
      ...size,
      name: `point-words-${{ corner: 'c', inline: 'a', edge: 'b' }[form]}${name}`,
      title: `表情落在几个字上 · ${{ corner: '角上：小一点，浮在这几个字的右上角，不占行', inline: 'A 行内：跟在这几个字后面', edge: 'B 边上：在气泡边上，和这几个字同一行' }[form]}`,
      wait: 900,
      render: () => {
        begin({ variant: 'emoji', point: true, changed: 'line', form });
        return (
          <SeenLab partner={who} film={{ at: null }} asTouch={size.width < 768}>
            <Page />
            <ChangedLayer />
            <PointLayer partner={who} />
          </SeenLab>
        );
      },
    })),
  ),
]);

export default designFrames;
