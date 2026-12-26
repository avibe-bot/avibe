// SCRATCH, a prototype to try with a finger (never merged). 「已看到」 on a partner's topic: the shipped chat
// page on made-up data, with one of five signs put onto it by kit/seen-lab. `try` is the page to hold;
// the `film-*` frames hold each sign's motion still at a moment, so that it can be read as pictures.
import { useEffect, useState } from 'react';

import type { WorkbenchMessage } from '@/context/ApiContext';
import { VOICE_MESSAGE_METADATA } from '@/lib/voiceMessage';

import regionUrl from '../../assets/annotation-region.svg';
import { frames, type FrameSpec } from '../../frame';
import { CHANGED_VARIANTS, ChangedLayer, ChangedStrip } from '../../kit/changed-lab';
import { type ChangedVariant, lab, labTime, type ReadyMessage, SEEN_VARIANTS, SeenLab, type SeenVariant, type Version } from '../../kit/seen-lab';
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

// ----- The same conversation with messages that were changed -----

/** What the partner adds to its last message each time it rewrites it. */
const TAILS = ['图我再核一遍。', '图核过了，七张都对。', '图核过了，七张都对；链接也都能打开。', '图和链接都核过了，周一上午发。', '图和链接都核过了，周一上午十点发。', '图和链接都核过了，周一上午十点发，发之前我告诉你。'];
/** Earlier wordings, oldest first, of messages the partner rewrote before he answered them. */
const REWRITTEN: Record<string, string[]> = {
  '标题现在是「话题，和一个伙伴聊一件事」。': ['标题现在是「话题：和一个伙伴，聊一件事」。'],
  '都点过了，没有坏的；错字改了两处。': ['都点过了，没有坏的。', '都点过了，没有坏的；错字改了一处。'],
};
/** Edited by him in the context page: the words the partner remembers were changed by a person. */
const EDITED: Record<string, string> = { '换完了，七张图都是这一版的。': '换完了，六张图都是这一版的。' };
const HIS_EDITED = '不要砍事实';
/** Rewritten twenty minutes ago, after he had read it: news to him when he opens the topic. */
const LAST = { now: '好，最后一版放在这里，周一上午发之前我再对一遍。', was: '好，最后一版放在这里，周一见。' };

function changedHistory(): { messages: WorkbenchMessage[]; versions: Record<string, Version[]> } {
  const versions: Record<string, Version[]> = {};
  const rows = history();
  const after = (iso: string, seconds: number) => new Date(new Date(iso).getTime() + seconds * 1000).toISOString();
  const messages = rows.map((each, index) => {
    const text = each.text ?? '';
    if (each.author === 'user') return text === HIS_EDITED ? { ...each, edited: true } : each;
    if (REWRITTEN[text]) {
      const all = [...REWRITTEN[text], text];
      versions[each.id] = all.map((wording, step) => ({ text: wording, at: after(each.created_at, step * 14) }));
      const at = versions[each.id][all.length - 1].at;
      // He was there: every wording has been on his screen.
      return { ...each, revision: all.length, revised_at: at, updated_at: at, read_at: after(at, 5), seen_revision: all.length };
    }
    if (EDITED[text]) {
      versions[each.id] = [{ text: EDITED[text], at: each.created_at }, { text, at: after(each.created_at, 31 * 60) }];
      return { ...each, edited: true };
    }
    if (index === rows.length - 1) {
      const at = stamp(20).created_at;
      versions[each.id] = [{ text: LAST.was, at: each.created_at }, { text: LAST.now, at }];
      return { ...each, text: LAST.now, revision: 2, revised_at: at, updated_at: at, seen_revision: 1 };
    }
    return each;
  });
  return { messages, versions };
}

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
  const past = opening.changed ? changedHistory() : { messages: history(), versions: {} };
  lab.begin({
    sessionId: TOPIC_ID,
    messages: [...past.messages, ...tail.map((each) => each.row)],
    unseen: tail.filter((each) => !each.seen).map((each) => each.row.id),
    variant: opening.variant,
    changed: opening.changed,
    versions: past.versions,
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

const isChanged = (value: string | null): value is ChangedVariant => CHANGED_VARIANTS.some((each) => each.id === value);
const OWN = '好，就这样';
const CHANGED_NAME: Record<ChangedVariant, string> = { today: '今天', line: 'A 一行字', edge: 'B 页边', pencil: 'C 只有笔' };
/** The changed mark at rest, on the end of the conversation; `open`: after one tap on the last message's mark. */
const changedAt = (changed: ChangedVariant, size: { width: number; height: number }, name: string, open = false): FrameSpec => ({
  ...revising,
  ...size,
  name: `${name}-${changed}${open ? '-open' : ''}`,
  title: `改过 · ${CHANGED_NAME[changed]}${open ? ' · 点开：旧的和新的在原地' : ' · 停着的样子'}`,
  wait: 600,
  ...(open ? { click: [changed === 'edge' ? '[data-changed-edge] >> nth=-1' : '[data-changed-mark] >> nth=-1'] } : {}),
  render: () => {
    begin({ variant: 'face', changed });
    return <SeenLab partner={who} film={{ at: null }} asTouch={size.width < 768}><Page /><ChangedLayer /></SeenLab>;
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
    title: '改过的标记，拿在手里试：上面换方案，让它改一次、连改五次，点标记看旧的和新的',
    render: () => {
      const changed = asked.get('c');
      const variant = asked.get('v');
      begin({ variant: isVariant(variant) ? variant : 'face', changed: isChanged(changed) ? changed : 'line', answers: ANSWERS });
      return (
        <SeenLab partner={who} strip={<ChangedStrip own={OWN} />} asTouch={asked.get('touch') === '1'}>
          <Page />
          <ChangedLayer />
        </SeenLab>
      );
    },
  },
  ...CHANGED_VARIANTS.map((each) => changedAt(each.id, phone, 'changed')),
  ...CHANGED_VARIANTS.filter((each) => each.id !== 'today').map((each) => changedAt(each.id, phone, 'changed', true)),
  ...CHANGED_VARIANTS.map((each) => changedAt(each.id, { width: 1280, height: 800 }, 'changed-desk')),
]);

export default designFrames;
