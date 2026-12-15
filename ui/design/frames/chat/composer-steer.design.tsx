// The composer of a Session while its Turn runs, with and without the steer setting
// (`ui.steer_session_messages`, Settings › Messages), drawn by the shipped ChatPage.
//
// Off (default, as today): the composer says the input will queue, and its button is 「排队发送」 with
// the clock. On: it says the message goes straight to the Agent, and the button is the plain 「发送」;
// what the reader sends is drawn in the transcript while it is taken in, not in the queue strip. The
// strip keeps listing what is really queued (a message the Agent refused, a Task's message).
// Each state is drawn with the box empty (the busy line) and with text typed (the send button: the plain
// 「发送」 when on, 「排队发送」 with the clock when off).
// Approved 2026-12-15 (owner): the busy line 「Agent 处理中，消息会直接送达…」 (`chat.compose.placeholderBusySteer`).
import en from '@/i18n/en.json';

import { frames, type FrameSpec } from '../../frame';
import { copyFor } from '../desktop/instances-fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, message, runningTurn, userSays } from './fixtures';

type Lang = 'zh' | 'en';

const messages = [
  userSays('Inbox 的未读数和侧边栏对不上，帮我查一下。', 26),
  agentSays('找到了：侧边栏只数了项目会话，伙伴的未读没算进去。我先改侧边栏，再对齐手机 Tab 的角标。', 22),
];

// The reader's own message, taken into the running Turn: drawn in the transcript as sending.
const steered = message('user', 'queued', '顺便把手机上的 Tab 角标也一起对齐。', 1, { state: 'steering' });

const frame = (name: string, title: string, device: 'desktop' | 'phone', steer: boolean, lang: Lang, typed: boolean): FrameSpec => ({
  name: `${name}${typed ? '-typed' : ''}-${lang}`,
  title: `${title}${typed ? ' · 已输入文字（看发送按钮）' : ' · 输入框为空（看提示语）'} · ${lang === 'zh' ? '中文' : 'English'}`,
  width: device === 'desktop' ? 1192 : 390,
  height: device === 'desktop' ? 560 : 844,
  status: 'shipped',
  route: chatRoute(),
  fixtures: {
    ...chatFixtures({
      session: { title: 'Inbox 未读数' },
      messages,
      draft: typed ? '改完顺便跑一下 InboxPage 的单测。' : undefined,
      queued: steer ? [steered] : [],
      turnState: runningTurn,
      ui: { steer_session_messages: steer },
    }),
    ...(lang === 'en' ? { copy: copyFor(en) } : {}),
  },
  render: device === 'desktop' ? chatDesktop : chatPhone,
});

const designFrames = frames(
  (['zh', 'en'] as const).flatMap((lang) => [false, true].flatMap((typed) => [
    frame('working-off', '输入框 · Agent 运行中 · 开关关闭（现在的样子）：输入将排队', 'desktop', false, lang, typed),
    frame('working-on', '输入框 · Agent 运行中 · 开关开启：消息直接送达，发出的消息留在对话里', 'desktop', true, lang, typed),
    frame('phone-working-off', '输入框 · Agent 运行中 · 开关关闭 · 手机', 'phone', false, lang, typed),
    frame('phone-working-on', '输入框 · Agent 运行中 · 开关开启 · 手机', 'phone', true, lang, typed),
  ])),
);

export default designFrames;
