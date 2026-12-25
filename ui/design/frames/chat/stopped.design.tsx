// What stands on the page when an answer does not come (proposed), on the shipped chat at phone width:
//   stopped             the person pressed Stop: one quiet line under his message says 「已停止」
//   early-stop          he pressed Stop before the program had taken the message: it waits in the box
//                       above the input, which says so
//   broken              the connection broke in the middle: what was written stays (Vibey), and the
//                       failure line opens with 「中断了」 where it says 「通知」 today, with the reason and Retry
//   unanswered(-topic)  the partner's work ended without an answer: the same quiet line, where the
//                       answer would have stood, in the main chat and in a topic
//   broke-after-word    a partner said a first word and its work then broke off with an error: the same
//                       quiet line under that word
//   goes-on             a run broke off and the Session goes on by itself: the quiet line that says so,
//                       then the answer
//   take-back(-chat), taken-back  under a message that says 「还没送达」: the arrow of the box above the
//                       input, which takes it back into the input
// Three forms, three meanings. How work ended or went on is one quiet centred line with its time; what he
// can act on carries its button; what is still in his hands stands at the input.
// Nothing here is new markup; each line is a shipped one carrying the proposed words, until the rows have
// types and fields of their own:
//   the quiet line       the shipped line of a changed profile (`bot_profile_changed`, ui/design:
//                        chat/bot-profile-changed); the line of a Session that goes on is built in the
//                        same classes
//   the box              the shipped queue strip holding a message for an explicit send, its title and
//                        its hint proposed through the `copy` fixture; its clock, which says that
//                        something is on its way, gives place to the square of the Stop button he pressed
//                        (a patch: the strip has no slot for its sign)
//   the arrow            the box's own button (`Undo2`, the classes of its row), set after the shipped
//                        「还没送达」 by a patch; that mark shows after five seconds, hence `wait`
//   the failure line     the shipped notice, its label proposed through `copy`
// Every sentence in the conversations is made up.
import { Square, Undo2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames, type FrameSpec } from '../../frame';
import { botConversationApi, demoBots, demoProjects, message as botMessage, type WorkbenchFixtures } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, CHAT_ID, chatFixtures, chatPhone, chatRoute, message, userSays } from './fixtures';

const [main] = team;

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The words -----

const STOPPED = pick('已停止', 'Stopped');
const GOES_ON = pick('前面有一轮出错中断了，接着做没做完的。', 'An earlier run broke off. Finishing what was still open.');
const UNANSWERED = pick('结束了，没有回答', 'Ended without an answer');
const BROKE_AFTER = pick('说完这句就出错中断了', 'Broke off with an error after this');
const copy = {
  interrupted: { 'chat.notifyLabel': { zh: '中断了', en: 'Interrupted' } },
  earlyStop: {
    'chat.queue.retryRequired': { zh: '已停止，还没发出 · {{count}}', en: 'Stopped before sending · {{count}}' },
    'chat.queue.retryHint': { zh: '点「立即发送」就会发出，也可以撤回到输入框。', en: 'Press "Send now" to send it, or move it back to the input.' },
  },
};

// ----- The main chat -----

const before = [
  botMessage('ses_main', 'm_before_ask', 'user', pick('周一的发布，现在还差什么？', 'What is still missing for Monday’s release?'), 9),
  botMessage('ses_main', 'm_before_answer', 'agent', pick('还差一次安全审查，首席安全官今天给结果。', 'One security review. The security officer reports today.'), 8),
];
const askText = pick('把这周的发布清单发一下。', 'Share this week’s release checklist.');
const ask = botMessage('ses_main', 'm_ask', 'user', askText, 3);

/** What had been written when the connection broke: it breaks off inside a sentence. */
const half = botMessage(
  'ses_main',
  'm_half',
  'agent',
  pick(
    '这周要发的有三项。第一项是试用登录，安全审查过了就能发；第二项是新的发布清单模板，产品经理还在改，周三之前能',
    'Three things ship this week. First, trial sign-in, as soon as the security review passes. Second, the new checklist template, which the product manager is still',
  ),
  2,
);

/** The quiet line, by the shipped row of a changed profile. */
const quiet = (id: string, text: string, minutesAgo = 1): WorkbenchMessage => ({
  ...botMessage('ses_main', id, 'agent', text, minutesAgo),
  author: 'system',
  source: 'system',
  type: 'notify',
  metadata: { event: 'bot_profile_changed' },
});

/** The answer that came after all. */
const whole = botMessage(
  'ses_main',
  'm_whole',
  'agent',
  pick('这周要发的有三项：试用登录、新的发布清单模板、桌面端的签名。清单放在发布频道了。', 'Three things ship this week: trial sign-in, the new checklist template and the Desktop signature. The checklist is in the release channel.'),
  1,
);

const turnId = 'turn_broken_demo';
const broken: WorkbenchMessage = {
  ...botMessage('ses_main', 'm_broken', 'agent', pick('和模型的连接断了。', 'Connection to the model lost.'), 1),
  type: 'notify',
  metadata: { event: 'backend_failure', backend: 'vibey', failure_id: `turn:${turnId}`, turn_id: turnId },
};

/** A first word, after which the work broke off. */
const firstWord = botMessage('ses_main', 'm_first_word', 'agent', pick('我先看一眼。', 'Let me have a look first.'), 2);

/** His message, held for him: stopped before the program had taken it. */
const heldAsk: WorkbenchMessage = {
  ...botMessage('ses_main', 'm_held', 'user', askText, 3),
  state: 'queued',
  requires_explicit_retry: true,
  retry_reason: 'stopped_before_start',
};

// Nothing else on the page asks for the eye: no partner is working, nothing is unread.
const mainChat = (transcript: WorkbenchMessage[], queued: WorkbenchMessage[] = []): WorkbenchFixtures => {
  const api = botConversationApi(main, team, transcript);
  const bootstrap = `/api/sessions/${main.session_id}/bootstrap`;
  return {
    ...teamFixtures,
    botStatus: {},
    unreadBySession: {},
    api: { ...agentsApi, ...api, [bootstrap]: { ...(api[bootstrap] as Record<string, unknown>), queued } },
  };
};

// ----- A topic with a partner -----

const TOPIC_ID = 'topk7m2x9qf4c';
const partner = demoBots[2];
const topicAsk = pick('先修时长，别的往后放。', 'Fix the duration first; the rest can wait.');
const topicBefore = [
  userSays(pick('飞书那边的语音消息丢了，帮我看看', 'Voice messages from Lark get lost. Can you look into it?'), 9),
  agentSays(pick('查到了：语音消息的时长也丢了，不只是文件。', 'Found it: the duration is lost too, not only the file.'), 8, { metadata: { author_backend: 'vibey' } }),
];
const topic = (messages: WorkbenchMessage[], draft?: string): WorkbenchFixtures =>
  chatFixtures({
    draft,
    session: {
      id: TOPIC_ID,
      title: pick('飞书语音消息丢失', 'Lost voice messages'),
      visibility: 'topic',
      partner: partner.handle,
      project_id: null,
      agent_name: null,
      agent_backend: null,
      model: null,
    },
    messages,
    api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
    extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
  });

// ----- An ordinary chat -----

const chatBefore = [
  userSays(pick('Inbox 的未读数和侧边栏对不上，帮我查一下。', 'The Inbox count and the sidebar disagree. Can you check?'), 9),
  agentSays(pick('找到了：侧边栏没有把伙伴的未读算进去。', 'Found it: the sidebar leaves the partners’ unread out.'), 8),
];
const chatAsk = pick('改吧，手机上的角标也一起对齐。', 'Fix it, and align the badge on the phone too.');

// ----- The two patches -----

/** The sign of the box: the square of the Stop button, where the clock stands. */
const stopSign: Patch = {
  key: 'stop-sign',
  find: (root) => root.querySelector('[data-queue-batch]')?.parentElement?.querySelector('svg') ?? null,
  place: 'replace',
  className: 'contents',
  // Filled: an empty square beside a title reads as a box to tick.
  node: <Square className="size-2.5 fill-current" aria-hidden="true" />,
};

/** After 「还没送达」: the arrow of the box above the input, as that row draws it. */
const takeBack: Patch = {
  key: 'take-back',
  find: (root) => root.querySelector('[data-undelivered]'),
  place: 'append',
  className: 'ml-0.5 inline-flex align-middle',
  node: (
    <Button type="button" variant="ghost" size="icon" className="size-6 shrink-0 text-muted hover:text-foreground">
      <Undo2 className="size-3.5" />
    </Button>
  ),
};

// ----- The frames -----

const size = { width: 390, height: 844, status: 'proposed' as const };
const inMain = (name: string, title: string, fixtures: WorkbenchFixtures, patches: Patch[] = []): FrameSpec => ({
  name,
  title: `回答没有来 · ${title}（手机 390px）`,
  ...size,
  route: '/chat/ses_main',
  fixtures,
  render: () => (
    <PatchedScreen patches={patches}>
      <PhoneConversation />
    </PatchedScreen>
  ),
});
const inChat = (name: string, title: string, id: string, fixtures: WorkbenchFixtures, patches: Patch[] = [], other: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title: `回答没有来 · ${title}（手机 390px）`,
  ...size,
  route: chatRoute(id),
  fixtures,
  render: () => <PatchedScreen patches={patches}>{chatPhone()}</PatchedScreen>,
  ...other,
});
const inTopic = (name: string, title: string, fixtures: WorkbenchFixtures) => inChat(name, title, TOPIC_ID, fixtures);
/** The shipped mark under his message shows once it has lasted five seconds. */
const afterTheMark = { wait: 5600 };

const designFrames = frames([
  inMain('stopped-phone', '按了停止', mainChat([...before, ask, quiet('m_stopped', STOPPED)])),
  inMain('early-stop-phone', '按了停止，消息还没被接走', { ...mainChat(before, [heldAsk]), copy: copy.earlyStop }, [stopSign]),
  inMain('broken-phone', '连接断了，写了一半', { ...mainChat([...before, ask, half, broken]), copy: copy.interrupted }),
  inMain('unanswered-phone', '伙伴结束了，没有回答', mainChat([...before, ask, quiet('m_unanswered', UNANSWERED)])),
  inTopic(
    'unanswered-topic-phone',
    '话题里，伙伴结束了，没有回答',
    topic([...topicBefore, userSays(topicAsk, 3), message('system', 'notify', UNANSWERED, 1, { metadata: { event: 'bot_profile_changed' } })]),
  ),
  inMain('broke-after-word-phone', '伙伴说了一句，然后出错中断', mainChat([...before, ask, firstWord, quiet('m_broke_after', BROKE_AFTER)])),
  inMain('goes-on-phone', '出错中断之后，自己接着做', mainChat([...before, ask, quiet('m_goes_on', GOES_ON, 2), whole])),
  // Taking back a message that says 「还没送达」.
  inChat('take-back-phone', '话题里：从「还没送达」撤回到输入框', TOPIC_ID, topic([...topicBefore, userSays(topicAsk, 3, { delivery_pending: true })]), [takeBack], afterTheMark),
  inChat('take-back-chat-phone', '普通对话里：从「还没送达」撤回到输入框', CHAT_ID, chatFixtures({ messages: [...chatBefore, userSays(chatAsk, 3, { delivery_pending: true })] }), [takeBack], afterTheMark),
  inChat('taken-back-phone', '话题里：撤回之后，话在输入框里', TOPIC_ID, topic(topicBefore, topicAsk)),
]);

export default designFrames;
