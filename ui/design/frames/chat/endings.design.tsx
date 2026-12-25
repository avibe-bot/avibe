// How a piece of work ended without the answer he waits for: one quiet centred line with its time, where it
// ended, the same for each. He pressed Stop; it ended without an answer (in a topic, where two of his
// messages stayed open, one line says so for both); an error ended it after its last words. An error in
// the middle keeps what was written, and its notice, with Retry, opens with 「中断了」. Every sentence is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { botConversationApi, demoBots, demoProjects, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const [main] = team;
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf4c';

/** Left open by work that ended a minute after the message it follows. */
const open = (row: WorkbenchMessage, end = row): WorkbenchMessage => ({
  ...row,
  unanswered: true,
  unanswered_at: new Date(Date.parse(end.created_at) + 60_000).toISOString(),
});

const mainRows = [
  botMessage('ses_main', 'm_before_ask', 'user', pick('周一的发布，现在还差什么？', 'What is still missing for Monday’s release?'), 9),
  botMessage('ses_main', 'm_before_answer', 'agent', pick('还差一次安全审查，首席安全官今天给结果。', 'One security review. The security officer reports today.'), 8),
  open(botMessage('ses_main', 'm_ask', 'user', pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 3)),
];

const ending = (type: string) => ({ ...botMessage('ses_main', 'm_end', 'system' as never, '', 2), author: 'system' as const, source: 'system' as const, type });
const mainPhone = (name: string, title: string, rows: WorkbenchMessage[]) => ({
  width: 390,
  height: 844,
  status: 'proposed' as const,
  name,
  title: `手机 · 主对话：${title}`,
  route: '/chat/ses_main',
  fixtures: { ...teamFixtures, botStatus: {}, unreadBySession: {}, api: { ...agentsApi, ...botConversationApi(main, team, rows) } },
  render: () => <PhoneConversation />,
});
const asked = { ...mainRows[2], unanswered: undefined, unanswered_at: undefined };

const second = userSays(pick('修完告诉我一声。', 'Tell me when it is done.'), 2);
const topicRows = [
  userSays(pick('飞书那边的语音消息丢了，帮我看看', 'Voice messages from Lark get lost. Can you look into it?'), 9),
  agentSays(pick('查到了：语音消息的时长也丢了，不只是文件。', 'Found it: the duration is lost too, not only the file.'), 8, { metadata: { author_backend: 'vibey' } }),
  open(userSays(pick('先修时长，别的往后放。', 'Fix the duration first; the rest can wait.'), 3), second),
  open(second),
];

const PHONE = { width: 390, height: 844, status: 'proposed' as const };

const designFrames = frames([
  mainPhone('stopped-phone', '已停止', [mainRows[0], mainRows[1], asked, ending('turn_stopped')]),
  mainPhone('unanswered-phone', '结束了，没有回答', mainRows),
  mainPhone('broken-phone', '连接断了，写了一半', [
    mainRows[0], mainRows[1], asked,
    botMessage('ses_main', 'm_half', 'agent', pick('清单有三项：版本说明、安全审查、', 'Three items: the release notes, the security review, '), 2),
    {
      ...botMessage('ses_main', 'm_broken', 'agent', pick('和模型的连接断了。', 'Connection to the model lost.'), 2),
      type: 'notify',
      metadata: { event: 'backend_failure', backend: 'vibey', failure_id: 'turn:demo_broken', turn_id: 'demo_broken' },
    },
  ]),
  mainPhone('failed-at-rest-phone', '说完这句就出错中断了', [
    mainRows[0], mainRows[1], asked,
    botMessage('ses_main', 'm_look', 'agent', pick('我先看一眼。', 'Let me look first.'), 3),
    ending('turn_failed_at_rest'),
  ]),
  {
    ...PHONE,
    name: 'unanswered-topic-phone',
    title: '手机 · 话题里：两条消息都没有回答，只说一次',
    route: chatRoute(TOPIC_ID),
    fixtures: chatFixtures({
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
      messages: topicRows,
      api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
      extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
    }),
    render: chatPhone,
  },
]);

export default designFrames;
