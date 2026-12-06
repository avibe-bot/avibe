// What 内容字号 does, drawn by doing it: one transcript at the bottom, the middle, and the top of
// its range, rendered by the shipped ChatPage from the setting it already reads.
//
// The transcript is chosen to carry the whole question: prose, a list, inline code, and a fenced
// block. Inline code has always been relative (0.88em); the fenced block was a hard 12px and stayed
// 12px at a 20px message, which is the one thing this design changes in src/index.css — scoped to
// `.vr-markdown--inherit-size`, so the chat scales and every other Markdown surface keeps its size.
//
// Every frame here holds 界面字号 at its default, because the two settings do not overlap: 界面字号
// scales the chrome around a message (header, composer, quick replies, the sidebar beside them) and
// the message text stays exactly the px this setting names. Making that independence visible needs
// the shipped bubble to divide its size by the interface scale, which only the implementation can
// do — so it is written down as a contract in the handoff rather than staged here with a fake.
import { frames } from '../../frame';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, chatSession, userSays } from './fixtures';

const messages = [
  userSays('回归环境里 Slack 的回复慢了很多，先看看是不是我们这边的问题。', 48),
  agentSays(
    '查到了，是出站那一跳在排队，不是 Slack 慢。`MessageDispatcher` 每条消息都等上一条的回执才发下一条：\n\n- 单条回复没差别\n- 一次回 4 条以上就开始明显堆积\n- 带附件的那条会把后面的全拖住\n\n改成按会话串行、跨会话并行就行。',
    44,
  ),
  userSays('那就按会话串行。改完把回归环境里的四个平台都跑一遍。', 20),
  agentSays(
    '改完了，四个平台都跑过。核心就这几行：\n\n```python\nasync def dispatch(self, msg: OutboundMessage) -> None:\n    async with self._lane(msg.session_id):\n        await self._transport.send(msg)\n```\n\n`_lane` 是按 `session_id` 取的锁，所以同一个会话仍然保序，不同会话互不等待。Slack 上 8 条连发从 6.2s 降到 1.4s。',
    6,
    { content: { quick_replies: ['跑一遍回归', '开 PR'] } },
  ),
];

const session = chatSession({ title: 'Slack 出站回复变慢' });
const at = (contentPx: number) =>
  chatFixtures({ session, messages, ui: { chat_message_font_size: contentPx } });

const DESKTOP = { width: 1192, height: 900 };
const PHONE = { width: 390, height: 844 };
const route = chatRoute();

const designFrames = frames([
  {
    name: 'content-default',
    title: '对话 · 内容字号 14（默认）',
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures: at(14),
    render: chatDesktop,
  },
  {
    name: 'content-large',
    title: '对话 · 内容字号 20（上限）',
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures: at(20),
    render: chatDesktop,
  },
  {
    name: 'content-small',
    title: '对话 · 内容字号 12（下限）',
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures: at(12),
    render: chatDesktop,
  },
  {
    name: 'phone-content-large',
    title: '对话 · 手机 · 内容字号 20',
    ...PHONE,
    status: 'proposed',
    route,
    fixtures: at(20),
    render: chatPhone,
  },
]);

export default designFrames;
