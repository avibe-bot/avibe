// An answer that ended early (proposed), on the shipped chat at phone width:
//   half     the person pressed Stop in the middle: what was written stays in its ordinary card, and
//            one quiet line under it says 「已停止」
//   nothing  the same Stop before anything was written: the quiet line alone
//   broken   the connection broke in the middle: what was written stays, and the failure line opens
//            with 「中断了」 where it says 「通知」 today, with the reason and Retry
// Nothing here is new markup. The quiet line is the shipped quiet line of a changed profile
// (`bot_profile_changed`, ui/design: chat/bot-profile-changed) carrying the proposed word, until the
// stopped row has a type of its own; the failure line is the shipped notice, its label proposed through
// the `copy` fixture. Every sentence in the conversation is made up.
import { frames, type FrameSpec } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';

const [main] = team;

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const earlier = [
  botMessage('ses_main', 'm_before_ask', 'user', pick('周一的发布，现在还差什么？', 'What is still missing for Monday’s release?'), 9),
  botMessage('ses_main', 'm_before_answer', 'agent', pick('还差一次安全审查，首席安全官今天给结果。', 'One security review. The security officer reports today.'), 8),
  botMessage('ses_main', 'm_ask', 'user', pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 3),
];

/** What had been written when the answer ended: it breaks off inside a sentence. */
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

const stopped = {
  ...botMessage('ses_main', 'm_stopped', 'agent', pick('已停止', 'Stopped'), 1),
  author: 'system' as const,
  source: 'system' as const,
  type: 'notify',
  metadata: { event: 'bot_profile_changed' },
};

const turnId = 'turn_broken_demo';
const broken = {
  ...botMessage('ses_main', 'm_broken', 'agent', pick('和模型的连接断了。', 'Connection to the model lost.'), 1),
  author: 'agent' as const,
  source: 'agent' as const,
  type: 'notify',
  metadata: { event: 'backend_failure', backend: 'vibey', failure_id: `turn:${turnId}`, turn_id: turnId },
};

// Nothing else on the page asks for the eye: no partner is working, nothing is unread.
const conversation = (transcript: ReturnType<typeof botMessage>[]) => ({
  ...teamFixtures,
  botStatus: {},
  unreadBySession: {},
  api: { ...agentsApi, ...botConversationApi(main, team, transcript) },
});

const phone = (name: string, title: string, fixtures: FrameSpec['fixtures']): FrameSpec => ({
  name,
  title: `提前结束的回答 · ${title}（手机 390px）`,
  width: 390,
  height: 844,
  status: 'proposed',
  route: '/chat/ses_main',
  fixtures,
  render: () => <PhoneConversation />,
});

const designFrames = frames([
  phone('half-phone', '按了停止，写了一半', conversation([...earlier, half, stopped])),
  phone('nothing-phone', '按了停止，还没写', conversation([...earlier, stopped])),
  phone('broken-phone', '连接断了，写了一半', {
    ...conversation([...earlier, half, broken]),
    copy: { 'chat.notifyLabel': { zh: '中断了', en: 'Interrupted' } },
  }),
]);

export default designFrames;
