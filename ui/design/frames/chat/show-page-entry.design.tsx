// Visualize on the phone (ShowPageLaunchControl in ChatPage's header): the first tap creates this
// conversation's Show Page and puts the build request into the composer, focused, unsent; he edits it or
// sends it himself. The chat stays in view so the sentence is seen (in Show Page view the composer is hidden).
// Shipped frames rendered from ChatPage (phone 390×844):
// - before: the chat about to be tapped (Visualize is the icon at the top right)
// - after: the request staged into an empty composer, focused
// - after-draft: a draft he had typed is kept; the request follows it on a new line
import { frames } from '../../frame';
import { agentSays, chatFixtures, chatPhone, chatRoute, CHAT_ID, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const messages = [
  userSays(tText('把 3.2.12 的发布节奏梳理一下：哪些已经合并，哪些还在等评审。', 'Lay out the 3.2.12 release: what has merged and what still waits for review.'), 12),
  agentSays(
    tText(
      '已合并 6 个 PR（语音按住说、未读分割线、Show Page 分享等），还有 2 个在等评审：\n\n1. **iOS 通知分组**：Codex 已通过，等 CI。\n2. **桌面端自更新**：第二轮评审中。\n\n预计周四可以切 RC。',
      'Six PRs have merged (hold-to-talk, unread divider, Show Page sharing…) and two wait for review:\n\n1. **iOS notification groups**: Codex passed, waiting on CI.\n2. **Desktop self-update**: in its second review round.\n\nAn RC can be cut on Thursday.',
    ),
    10,
  ),
];

// The first open creates the page; the staged sentence is saved as the draft.
const ensure = {
  [`POST /api/show-pages/${CHAT_ID}/ensure`]: { ok: true, existed: false, visibility: 'private', share_id: null },
  [`/api/sessions/${CHAT_ID}/draft`]: { ok: true },
  [`/api/sessions/${CHAT_ID}/browser-handovers`]: { handovers: [] },
};
const PhoneChat = chatPhone;
const tapVisualize = 'role=button[name="{t:chat.showPage.open}"]';

const designFrames = frames([
  {
    name: 'phone-before',
    title: '可视化 · 点按之前（手机 390，右上角的可视化入口）',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: tText('3.2.12 发布节奏', '3.2.12 release plan') }, messages, api: ensure }),
    wait: 150,
    render: () => <PhoneChat />,
  },
  {
    name: 'phone-after',
    title: '可视化 · 点按之后（请求放进输入框并聚焦，未发送）',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: tText('3.2.12 发布节奏', '3.2.12 release plan') }, messages, api: ensure }),
    click: [tapVisualize],
    wait: 250,
    render: () => <PhoneChat />,
  },
  {
    name: 'phone-after-draft',
    title: '可视化 · 输入框已有草稿（草稿保留，请求另起一行）',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { title: tText('3.2.12 发布节奏', '3.2.12 release plan') },
      messages,
      draft: tText('风险项单独列出来', 'List the risks separately'),
      api: ensure,
    }),
    click: [tapVisualize],
    wait: 250,
    render: () => <PhoneChat />,
  },
]);

export default designFrames;
