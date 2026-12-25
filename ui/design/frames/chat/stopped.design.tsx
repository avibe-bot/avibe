// What stands on the page when an answer does not come (proposed), on the shipped chat at phone width:
//   stopped             the person pressed Stop: one quiet line under his message says 「已停止」
//   early-stop          he pressed Stop before the program had taken the message: it waits in the box
//                       above the input, which says so
//   broken              the connection broke in the middle: what was written stays (Vibey), and the
//                       failure line opens with 「中断了」 where it says 「通知」 today, with the reason and Retry
//   unanswered(-topic)  the partner's work ended without an answer: one small line right under his
//                       message, where 「还没送达」 stands, in the main chat and in a topic
//   unanswered-line(-topic)  the same fact as a quiet line where the answer would have stood, in the
//                       look of 「已停止」: both say that the work ended and nothing is left to do
//   goes-on             a run broke off and the Session goes on by itself: the quiet line that says so,
//                       then the answer
// Nothing here is new markup; each line is a shipped one carrying the proposed words, until the rows have
// types and fields of their own:
//   the quiet line       the shipped line of a changed profile (`bot_profile_changed`, ui/design:
//                        chat/bot-profile-changed); the line of a Session that goes on is built in the
//                        same classes
//   the box              the shipped queue strip holding a message for an explicit send, its title and
//                        its hint proposed through the `copy` fixture
//   the failure line     the shipped notice, its label proposed through `copy`
//   the line under his message  the shipped 「还没送达」 mark, its words proposed through `copy`; it shows
//                        after five seconds, hence `wait`
// Every sentence in the conversations is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames, type FrameSpec } from '../../frame';
import { botConversationApi, demoBots, demoProjects, message as botMessage, type WorkbenchFixtures } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatFixtures, chatPhone, chatRoute, message, userSays } from './fixtures';

const [main] = team;

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The words -----

const STOPPED = pick('已停止', 'Stopped');
const GOES_ON = pick('前面有一轮出错中断了，接着做没做完的。', 'An earlier run broke off with an error. Going on with what was still open.');
const UNANSWERED = { zh: '这一轮结束了，没有回答', en: 'This run ended without an answer.' };
const copy = {
  interrupted: { 'chat.notifyLabel': { zh: '中断了', en: 'Interrupted' } },
  earlyStop: {
    'chat.queue.retryRequired': { zh: '已停止，还没发出 · {{count}}', en: 'Stopped before sending · {{count}}' },
    'chat.queue.retryHint': { zh: '点「立即发送」就会发出，也可以撤回到输入框。', en: 'Press "Send now" to send it, or move it back to the input.' },
  },
  unanswered: { 'bots.conversation.undelivered': UNANSWERED },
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
const topic = (messages: WorkbenchMessage[]): WorkbenchFixtures =>
  chatFixtures({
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

// ----- The frames -----

const size = { width: 390, height: 844, status: 'proposed' as const };
const inMain = (name: string, title: string, fixtures: WorkbenchFixtures, other: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title: `回答没有来 · ${title}（手机 390px）`,
  ...size,
  route: '/chat/ses_main',
  fixtures,
  render: () => <PhoneConversation />,
  ...other,
});
const inTopic = (name: string, title: string, fixtures: WorkbenchFixtures, other: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title: `回答没有来 · ${title}（手机 390px）`,
  ...size,
  route: chatRoute(TOPIC_ID),
  fixtures,
  render: chatPhone,
  ...other,
});
/** The shipped mark under his message shows once it has lasted five seconds. */
const afterTheMark = { wait: 5600 };

const designFrames = frames([
  inMain('stopped-phone', '按了停止', mainChat([...before, ask, quiet('m_stopped', STOPPED)])),
  inMain('early-stop-phone', '按了停止，消息还没被接走', { ...mainChat(before, [heldAsk]), copy: copy.earlyStop }),
  inMain('broken-phone', '连接断了，写了一半', { ...mainChat([...before, ask, half, broken]), copy: copy.interrupted }),
  inMain('unanswered-phone', '伙伴没有回答：他的消息下面', { ...mainChat([...before, { ...ask, delivery_pending: true }]), copy: copy.unanswered }, afterTheMark),
  inTopic(
    'unanswered-topic-phone',
    '话题里，伙伴没有回答：他的消息下面',
    { ...topic([...topicBefore, userSays(topicAsk, 3, { delivery_pending: true })]), copy: copy.unanswered },
    afterTheMark,
  ),
  inMain('goes-on-phone', '出错中断之后，自己接着做', mainChat([...before, ask, quiet('m_goes_on', GOES_ON, 2), whole])),
  inMain('unanswered-line-phone', '伙伴没有回答：安静的一行', mainChat([...before, ask, quiet('m_unanswered', pick(UNANSWERED.zh, UNANSWERED.en))])),
  inTopic(
    'unanswered-line-topic-phone',
    '话题里，伙伴没有回答：安静的一行',
    topic([...topicBefore, userSays(topicAsk, 3), message('system', 'notify', pick(UNANSWERED.zh, UNANSWERED.en), 1, { metadata: { event: 'bot_profile_changed' } })]),
  ),
]);

export default designFrames;
