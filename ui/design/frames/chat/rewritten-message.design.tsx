// A Bot's latest message can be rewritten in place until the person replies, or withdrawn (proposal).
// Drawn in the shipped chat with a Bot: every ordinary row is ChatPage's own, and the one row the proposal
// changes is placed among them (kit/rewritten-message). Phone 390 and desktop 1192, light and dark; the
// same frames read in English with `--lang en`.
//   heads         the head in its three states: plain, 「10-31 17:40 改写」 on an answered message, 「正在改写…」
//                 on the latest one, whose buttons stand down meanwhile
//   since         he returns: the latest message was rewritten since he last saw it
//   since-long    the same on a message taller than the screen: the chat opens at its end, where the line is
//   since-long-top  the alternative that was not chosen: the line as the bubble's first line is out of sight
//   withdrawn     a withdrawn message: its head is the whole row
//   edited        a message the person edited in the context editor (the shipped tag, with the word it is
//                 to carry from now on, 「已编辑」), alone and together with a rewrite stamp
//   scrolled-up   a rewrite lands while he reads the record above: nothing moves and nothing marks it (the
//                 frame opens on an earlier message through the chat's own link to a message)
//   landed        a rewrite lands while the message is the last row and he is at the end
//   typing        the same while he is typing a reply: the composer and his draft do not move
// And the moments as timed strips of their key poses (the motion tokens are docs/plans/web-ui-motion.md's):
//   swap          a new version lands: what leaves, what comes, in which order, and what the wash does
//   swap-blocks   the same when the new version has fewer buttons, or none
//   swap-reduced  its reduced-motion form
//   withdraw      a message withdrawn while he looks at it
import type { ReactNode } from 'react';
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';
import type { WorkbenchMessage } from '@/context/ApiContext';
import { formatLocalDateTime } from '@/lib/relativeTime';

import { frames, type FrameSpec } from '../../frame';
import { type Block, type Paragraph, type Pose, RewrittenMessage, Storyboard } from '../../kit/rewritten-message';
import { bot, botConversationApi, mainBot, message } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, teamFixtures } from '../../shell/teamFixtures';
import { consolePage } from '../workbench/fixtures';
import { at, withChatProviders } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

// ----- The Bot and its conversation -----

const pm = bot('pm', tText('产品经理', 'Product lead'), tText('需求池整理与优先级', 'Backlog and priorities'), { kind: 'emoji', emoji: '🧭', hue: 42 });
const bots = [mainBot, pm];
const ID = pm.session_id;

const says = (id: string, author: 'user' | 'agent', zh: string, en: string, minutesAgo: number) => message(ID, id, author, tText(zh, en), minutesAgo);

const asked = says('m1', 'user', '欢迎流程周一能上线吗？', 'Can the welcome flow ship on Monday?', 26 * 60);
const plain = says('m2', 'agent', '能。清单上还剩两项：安全审查和帮助文档，都排在周五。', 'Yes. Two items are left on the checklist, the security review and the help pages, both set for Friday.', 26 * 60 - 1);
const answered = says('m3', 'user', '改到周三', 'Move it to Wednesday', 22 * 60);

// ----- The words (what the proposal adds reads from here; the final words are Product's) -----

const copy = {
  rewritten: (at: string) => tText(`${at} 改写`, `Rewritten ${at}`),
  rewriting: tText('正在改写…', 'Rewriting…'),
  withdrawn: (at: string) => tText(`${at} 撤回`, `Withdrawn ${at}`),
  since: tText('你上次看过之后改写过', 'Rewritten since you last looked'),
};

/** The message that asked for a decision, as it stood once the review was in. */
const decision: Paragraph[] = [
  tText('安全审查周五下午出了结果：试用登录有一处要改，改完要再验一次。', 'The security review came back Friday afternoon: one thing in trial sign-in has to change, and be checked again after.'),
  tText('所以周一上不了。上线改到周三，还是周一先上不含试用登录的那一半？我的建议：改到周三。', 'So Monday is out. Move the launch to Wednesday, or ship the half without trial sign-in on Monday? My suggestion: Wednesday.'),
];
const decisionBlock: Block = { options: [tText('改到周三', 'Move it to Wednesday'), tText('周一先上一半', 'Ship half on Monday')] };

/** The latest message: what is left, and one question. */
const latestBefore: Paragraph[] = [
  tText('上线改到周三了，清单和日历都已更新。', 'The launch is moved to Wednesday; the checklist and the calendar are updated.'),
  tText('帮助文档还差截图。截图用浅色还是深色？我的建议：浅色，和官网一致。', 'The help pages still need screenshots. Light or dark? My suggestion: light, to match the website.'),
];
const latestBlock: Block = { options: [tText('按建议，用浅色', 'Light, as suggested'), tText('用深色', 'Dark')] };
/** The same message after the Bot rewrote it: one paragraph is new, the question has changed. */
const latestAfter = (wash?: 'full' | 'half'): Paragraph[] => [
  tText('上线改到周三了，清单和日历都已更新。', 'The launch is moved to Wednesday; the checklist and the calendar are updated.'),
  { text: tText('复验约在周二上午十点，首席安全官来做。', 'The re-check is booked for Tuesday at ten, with the security lead.'), wash },
  { text: tText('帮助文档的截图我先按浅色做了一版，放在清单里。要不要再出一套深色的？你不回，就只用浅色。', 'I made the help screenshots in light and put them in the checklist. Should I make a dark set too? If you do not answer, light only.'), wash },
];
const latestAfterBlock: Block = { options: [tText('再出一套深色', 'Make a dark set'), tText('浅色就够', 'Light is enough')] };

/** A message taller than a phone screen: the week, item by item. */
const week: Paragraph[] = [
  tText('这一周的进展，按清单的顺序：', 'This week, in checklist order:'),
  tText('1. 欢迎流程：三屏都已合入，文案你周二看过。', '1. Welcome flow: all three screens are merged; you read the copy on Tuesday.'),
  tText('2. 试用登录：安全审查要改的那一处已经改完，等周二上午复验。', '2. Trial sign-in: the one change the security review asked for is done and waits for Tuesday’s re-check.'),
  tText('3. 帮助文档：正文写完，截图做了浅色一版。', '3. Help pages: the text is written and the screenshots exist in light.'),
  tText('4. 发布说明：初稿在清单里，等前三项定了再收尾。', '4. Release notes: a draft is in the checklist and closes once the first three are settled.'),
  tText('5. 定价页：数字没有变，换了两张图。', '5. Pricing page: the numbers are unchanged; two pictures were replaced.'),
  tText('6. 邮件通知：模板过了一遍，退订链接已经验证。', '6. Email notices: the templates were checked and the unsubscribe link verified.'),
  tText('7. 数据看板：新增了试用转正这一栏，周三起有数。', '7. Dashboard: a column for trial conversions is added and fills from Wednesday.'),
  tText('8. 回滚预案：演练过一次，用时十一分钟。', '8. Rollback plan: rehearsed once, eleven minutes.'),
  tText('9. 客服话术：常见的十二个问题都有了回答，上线当天有人值班。', '9. Support replies: the twelve common questions have answers, and someone is on duty on launch day.'),
  tText('10. 官网首页：新的首屏等定价页的两张图一起换。', '10. Website home: the new first screen goes live with the two pricing pictures.'),
  tText('11. 应用商店：截图和说明已经提交，审核通常两天。', '11. App store: screenshots and description are submitted; review usually takes two days.'),
  tText('只有第 2 项会影响周三上线。复验不过的话，要不要先上不含试用登录的那一半？你不回，就整体顺延。', 'Only item 2 can move Wednesday. If the re-check fails, should the half without trial sign-in ship first? If you do not answer, everything slips together.'),
];
const weekBlock: Block = { options: [tText('先上一半', 'Ship half first'), tText('整体顺延', 'Slip together')] };

/** Enough earlier rows that the record fills more than a screen. */
const record: WorkbenchMessage[] = [
  says('r1', 'user', '把这周清单上的项目按风险排一下。', 'Sort this week’s checklist by risk.', 30 * 60),
  says('r2', 'agent', '排好了。风险最高的是试用登录，其次是帮助文档；其余六项都按时。', 'Sorted. Trial sign-in carries the most risk, then the help pages; the other six are on time.', 30 * 60 - 2),
  says('r3', 'user', '试用登录具体卡在哪？', 'What exactly holds trial sign-in up?', 29 * 60),
  says('r4', 'agent', '卡在安全审查：令牌刷新那条路径要先升级依赖，登录本身没有问题。首席安全官周五下午给结论。', 'The security review: the token refresh path needs a dependency upgrade first; sign-in itself is fine. The security lead reports Friday afternoon.', 29 * 60 - 3),
  says('r5', 'user', '帮助文档呢？', 'And the help pages?', 28 * 60),
  says('r6', 'agent', '正文写完了，差截图。截图要等欢迎流程的最后一屏定稿，预计周五上午。', 'The text is written; the screenshots are missing. They wait for the last welcome screen to be final, expected Friday morning.', 28 * 60 - 2),
  says('r7', 'user', '好，周五再看。', 'Good, I will look again on Friday.', 27 * 60),
  says('r8', 'agent', '好。有变化我会直接改在最新一条里。', 'Good. If anything changes I will rewrite my latest message.', 27 * 60 - 1),
  asked,
  plain,
];

// ----- Drawing the row among the shipped ones -----

const row = (id: string) => (root: HTMLElement) => root.querySelector(`[data-message-id="${id}"]`);
/** The proposed row, placed after one of the transcript's own rows. */
const after = (key: string, id: string, node: ReactNode): Patch => ({ key, find: row(id), place: 'after', className: 'flex w-full', node });

/** The Bot's row, with the foot every row has (the time it was first sent). */
const speaker = (minutesAgo: number) => ({ name: pm.display_name, avatar: pm.avatar, time: formatLocalDateTime(at(minutesAgo)) });
const decided = speaker(25 * 60);
const latest = speaker(21 * 60);

const fixturesOf = (messages: WorkbenchMessage[], draft = '') => {
  const api = botConversationApi(pm, bots, messages);
  const bootstrap = `/api/sessions/${ID}/bootstrap`;
  return {
    ...teamFixtures,
    bots,
    copy: editedTag,
    api: { ...agentsApi, ...api, [bootstrap]: { ...(api[bootstrap] as object), draft: { text: draft, updated_at: null } } },
  };
};

const chat = withChatProviders(
  <Routes>
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes>,
);
const onDesktop = (patches: Patch[]) => consolePage(<PatchedScreen patches={patches}>{chat}</PatchedScreen>);
const onPhone = (patches: Patch[]) => () => (
  <PatchedScreen patches={patches}>
    <PhoneConversation />
  </PatchedScreen>
);

/** The context editor's tag gives 改写 to the Bot's rewrite and reads 「已编辑」 (its English stays "Edited"). */
const editedTag = { 'chat.messageEditedTag': { zh: '已编辑', en: 'Edited' } };

type Scene = { name: string; title: string; messages: WorkbenchMessage[]; patches: Patch[]; draft?: string; route?: string; desktopHeight?: number };

const scenes: Scene[] = [
  {
    name: 'heads',
    title: '改写的消息 · 头部的三种状态：平常、改写过、正在改写',
    messages: [asked, plain, answered],
    patches: [
      after('decided', plain.id, <RewrittenMessage {...decided} stamp={copy.rewritten('10-31 17:40')} paragraphs={decision} block={{ ...decisionBlock, chosen: decisionBlock.options[0] }} />),
      after('latest', answered.id, <RewrittenMessage {...latest} stamp={copy.rewriting} paragraphs={latestBefore} block={{ ...latestBlock, state: 'stood-down' }} />),
    ],
    desktopHeight: 860,
  },
  {
    name: 'since',
    title: '改写的消息 · 他回来：上次看过之后改写过',
    messages: [asked, plain, answered],
    patches: [
      after('decided', plain.id, <RewrittenMessage {...decided} stamp={copy.rewritten('10-31 17:40')} paragraphs={decision} block={{ ...decisionBlock, chosen: decisionBlock.options[0] }} />),
      after('latest', answered.id, <RewrittenMessage {...latest} stamp={copy.rewritten('15:42')} paragraphs={latestAfter()} since={copy.since} block={latestAfterBlock} />),
    ],
    desktopHeight: 900,
  },
  {
    name: 'since-long',
    title: '改写的消息 · 比一屏长：聊天停在它的末尾，那一行就在那里',
    messages: [asked, plain],
    patches: [after('latest', plain.id, <RewrittenMessage {...latest} stamp={copy.rewritten('15:42')} paragraphs={week} since={copy.since} block={weekBlock} />)],
  },
  {
    name: 'since-long-top',
    title: '改写的消息 · 没有选的做法：那一行在气泡最上面，进来时看不到',
    messages: [asked, plain],
    patches: [after('latest', plain.id, <RewrittenMessage {...latest} stamp={copy.rewritten('15:42')} paragraphs={week} since={copy.since} sincePlace="top" block={weekBlock} />)],
  },
  {
    name: 'withdrawn',
    title: '撤回的消息 · 只剩头部这一行',
    messages: [asked, plain, says('m4', 'agent', '复验约好了：周二上午十点，首席安全官来做。', 'The re-check is booked: Tuesday at ten, with the security lead.', 6)],
    patches: [after('gone', plain.id, <RewrittenMessage {...speaker(20)} stamp={copy.withdrawn('15:48')} />)],
    desktopHeight: 620,
  },
  {
    name: 'edited',
    title: '改写的消息 · 他在上下文里编辑过的消息：单独的标签，和改写的时间在一起',
    messages: [asked, { ...plain, edited: true }, answered],
    patches: [
      after('decided', plain.id, <RewrittenMessage {...decided} stamp={copy.rewritten('10-31 17:40')} edited paragraphs={decision} block={{ ...decisionBlock, chosen: decisionBlock.options[0] }} />),
    ],
    desktopHeight: 620,
  },
  {
    name: 'scrolled-up',
    title: '改写的消息 · 他在上面翻记录时改写落下：什么都不动，什么都不标',
    messages: record,
    patches: [after('latest', plain.id, <RewrittenMessage {...latest} stamp={copy.rewritten('16:00')} paragraphs={latestAfter()} block={latestAfterBlock} />)],
    route: `/chat/${ID}?msg=r3`,
    desktopHeight: 620,
  },
  {
    name: 'landed',
    title: '改写的消息 · 它是最后一条、他在末尾时改写落下',
    messages: [asked, plain, answered],
    patches: [
      after('decided', plain.id, <RewrittenMessage {...decided} stamp={copy.rewritten('10-31 17:40')} paragraphs={decision} block={{ ...decisionBlock, chosen: decisionBlock.options[0] }} />),
      after('latest', answered.id, <RewrittenMessage {...latest} stamp={copy.rewritten('16:00')} paragraphs={latestAfter('full')} block={latestAfterBlock} />),
    ],
    desktopHeight: 900,
  },
  {
    name: 'typing',
    title: '改写的消息 · 他正在打字时改写落下：输入框和草稿不动',
    messages: [asked, plain, answered],
    patches: [
      after('decided', plain.id, <RewrittenMessage {...decided} stamp={copy.rewritten('10-31 17:40')} paragraphs={decision} block={{ ...decisionBlock, chosen: decisionBlock.options[0] }} />),
      after('latest', answered.id, <RewrittenMessage {...latest} stamp={copy.rewritten('16:00')} paragraphs={latestAfter('full')} block={latestAfterBlock} />),
    ],
    draft: tText('浅色就行，不过首页那张', 'Light is fine, but the one on the home page'),
    desktopHeight: 900,
  },
];

const inChat = scenes.flatMap((scene): FrameSpec[] => {
  const shared = { status: 'proposed' as const, route: scene.route ?? `/chat/${ID}`, fixtures: fixturesOf(scene.messages, scene.draft) };
  return [
    { ...shared, name: `${scene.name}-phone`, title: `${scene.title} · 手机`, width: 390, height: 844, render: onPhone(scene.patches) },
    { ...shared, name: `${scene.name}-desktop`, title: `${scene.title} · 桌面`, width: 1192, height: scene.desktopHeight ?? 760, render: onDesktop(scene.patches) },
  ];
});

// ----- The moments, pose by pose -----

const now = speaker(21 * 60);
const stampNow = copy.rewritten('16:00');
const leaving = (paragraphs: Paragraph[], from: number): Paragraph[] =>
  paragraphs.map((each, index) => (index < from ? each : { text: typeof each === 'string' ? each : each.text, ink: 'gone' as const }));
const arriving = (paragraphs: Paragraph[]): Paragraph[] =>
  paragraphs.map((each) => (typeof each === 'string' ? each : { ...each, ink: 'half' as const }));

const swap: Pose[] = [
  {
    at: tText('之前 · 最长 30 秒', 'Before · up to 30 s'),
    what: tText(
      '有预告时：头部换成「正在改写…」（fast）。字不动，照常能读。按钮淡到锁住的样子（fast），从第一帧起不接受点按。没有预告，就没有这一步。改写没有发生：头部和按钮退回原样（fast），别的都不动。',
      'With a warning: the head changes to “Rewriting…” (fast). The words stay and can be read. The buttons fade to their locked look (fast) and take no tap from the first frame. Without a warning this step does not exist. If the rewrite does not happen, the head and the buttons return (fast); nothing else changes.',
    ),
    row: <RewrittenMessage {...now} stamp={copy.rewriting} paragraphs={latestBefore} block={{ ...latestBlock, state: 'stood-down' }} />,
  },
  {
    at: '0 – 90 ms',
    what: tText(
      '新的一版到了。头部换成改写的时间（fast）。变了的段落，旧字淡出（instant，exit）；旧按钮同时淡出，这一帧起不接受点按。没变的段落不动。',
      'The new version is here. The head changes to the time of the rewrite (fast). In the paragraphs that changed the old words fade out (instant, exit); the old buttons fade out with them and take no tap from this frame. Paragraphs that did not change do not move.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={leaving(latestBefore, 1)} block={{ ...latestBlock, state: 'held' }} />,
  },
  {
    at: tText('90 ms 起', 'From 90 ms'),
    what: tText(
      '旧字淡到一成，新字才进来（base，enter），两版的字不叠在一起。新字底下垫着一层淡薄荷色，从第一帧就在。气泡换到新的大小，上面的对话跟着滑到位，和一段内容展开或收起一样（展开 440 ms，收起 350 ms，move）。按钮的位置空着。',
      'The new words come once the old ones are down to a tenth (base, enter), so the two versions never overlap. A pale mint wash lies under the new words from their first frame. The bubble takes its new size and the conversation above glides with it, as when a disclosure opens or closes (440 ms open, 350 ms close, move). The buttons’ place stays empty.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={arriving(latestAfter('full'))} block={{ ...latestAfterBlock, state: 'held' }} />,
  },
  {
    at: tText('约 530 ms · 气泡到位', 'About 530 ms · the bubble has arrived'),
    what: tText(
      '新按钮最后进来（fast，enter），第一帧起就能点。从 0 ms 到这里，屏幕上没有可以点的按钮；两排按钮从不同时出现。',
      'The new buttons come last (fast, enter) and take taps from their first frame. From 0 ms until now there was no button to tap; the two blocks are never on screen together.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={latestAfter('full')} block={latestAfterBlock} />,
  },
  {
    at: tText('之后 3 秒', 'The next 3 s'),
    what: tText(
      '那层淡色退掉（3 s，ease-out，只动透明度：和搜索跳转的高亮同一个时长和曲线），然后拿掉。停下来就是一条普通的消息。',
      'The wash fades out (3 s, ease-out, opacity only: the duration and curve of the search jump’s highlight) and is removed. At rest it is an ordinary message.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={latestAfter()} block={latestAfterBlock} />,
  },
];

const threeOptions: Block = { options: [...latestBlock.options, tText('两种都出', 'Both')] };
const settled: Paragraph[] = [
  latestAfter('full')[0],
  latestAfter('full')[1],
  { text: tText('帮助文档的截图，浅色和深色两套都做好了，放在清单里。现在没有要你定的。', 'The help screenshots exist in light and in dark, both in the checklist. Nothing needs you now.'), wash: 'full' },
];

const swapBlocks: Pose[] = [
  {
    at: tText('之前', 'Before'),
    what: tText('三个按钮。', 'Three buttons.'),
    row: <RewrittenMessage {...now} paragraphs={latestBefore} block={threeOptions} />,
  },
  {
    at: tText('变少', 'Fewer'),
    what: tText(
      '旧的一排整排淡出，新的一排整排淡入，按自己的字排开。没有哪个按钮从旧位置滑到新位置：人是对着字点的，字在手指底下挪动才是危险。',
      'The old block fades out whole and the new one fades in whole, laid out by its own words. No button slides from an old place to a new one: a tap aims at words, and words that move under a finger are the danger.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={latestAfter('full')} block={latestAfterBlock} />,
  },
  {
    at: tText('没有了', 'None'),
    what: tText(
      '旧的一排淡出之后，它的位置随气泡一起合上，没有东西进来。',
      'After the old block has faded, its place closes with the bubble’s move and nothing comes in.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={settled} />,
  },
];

const swapReduced: Pose[] = [
  {
    at: '0 ms',
    what: tText(
      '旧按钮直接拿掉。变了的段落，旧字和新字在原地交叉淡化（fast）。气泡直接换到新的大小，对话不滑动。',
      'The old buttons are removed at once. In the paragraphs that changed, the old and the new words cross-fade in place (fast). The bubble takes its new size at once; the conversation does not glide.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={arriving(latestAfter('full'))} block={{ ...latestAfterBlock, state: 'held' }} />,
  },
  {
    at: '160 ms',
    what: tText(
      '新按钮淡入（fast）。那层淡色照常 3 秒退掉：它只是透明度，不是位移。',
      'The new buttons fade in (fast). The wash fades over 3 s as usual: it is opacity, not movement.',
    ),
    row: <RewrittenMessage {...now} stamp={stampNow} paragraphs={latestAfter('full')} block={latestAfterBlock} />,
  },
];

const withdraw: Pose[] = [
  {
    at: tText('之前', 'Before'),
    what: tText('最新的一条，带着按钮。', 'The latest message, with its buttons.'),
    row: <RewrittenMessage {...now} paragraphs={latestBefore} block={latestBlock} />,
  },
  {
    at: '0 – 90 ms',
    what: tText(
      '字和按钮一起淡出（instant，exit），这一帧起按钮不接受点按。头部换成撤回的时间（fast）。',
      'The words and the buttons fade out together (instant, exit); the buttons take no tap from this frame. The head changes to the time of the withdrawal (fast).',
    ),
    row: <RewrittenMessage {...now} stamp={copy.withdrawn('16:00')} paragraphs={leaving(latestBefore, 0)} block={{ ...latestBlock, state: 'held' }} />,
  },
  {
    at: tText('90 ms 起', 'From 90 ms'),
    what: tText(
      '气泡的位置合上，对话滑到位，和一段内容收起一样（350 ms，move）。留下头部这一行，它就是这条消息。减少动态效果时：一次交叉淡化（fast），不滑动。',
      'The bubble’s place closes and the conversation glides to it, as when a disclosure closes (350 ms, move). The head stays: it is the message now. With reduced motion: one cross-fade (fast), no glide.',
    ),
    row: <RewrittenMessage {...now} stamp={copy.withdrawn('16:00')} />,
  },
];

const strip = (name: string, title: string, note: string, poses: Pose[], height: number): FrameSpec => ({
  name,
  title,
  width: 760,
  height,
  status: 'proposed',
  render: () => <Storyboard title={title} note={note} poses={poses} />,
});

const moments: FrameSpec[] = [
  strip(
    'swap',
    tText('改写落下的那一下', 'The moment a new version lands'),
    tText(
      '他在末尾，这条消息就在眼前。只动透明度和位置，高度不做动画。时间和曲线都是产品动效规范里已有的。',
      'He is at the end with the message in view. Only opacity and position move; height is never animated. Every time and curve is one of the product’s motion tokens.',
    ),
    swap,
    1580,
  ),
  strip(
    'swap-blocks',
    tText('按钮变少，或者没有了', 'Fewer buttons, or none'),
    tText('同一下，只有气泡下面不一样。画的是气泡到位之后。', 'The same moment; only what stands under the bubble differs. Drawn once the bubble has arrived.'),
    swapBlocks,
    920,
  ),
  strip(
    'swap-reduced',
    tText('改写落下 · 减少动态效果', 'A new version lands · reduced motion'),
    tText('没有位移，没有先后错开；只有淡化。', 'Nothing travels and nothing is staggered; only fades.'),
    swapReduced,
    720,
  ),
  strip(
    'withdraw',
    tText('撤回的那一下', 'The moment a message is withdrawn'),
    tText('只有最新的一条可以撤回。撤回之后这一行一直留在记录里。', 'Only the latest message can be withdrawn. Its row stays in the record afterwards.'),
    withdraw,
    740,
  ),
];

export default frames([...inChat, ...moments]);
