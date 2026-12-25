// What becomes of a Session's work and concerns him, in its main chat alone. He pressed Stop: one quiet
// centred line, 「正在停止…」 at once in place of the sign of work, then 「已停止」 with its time. An error in the middle: what was written stays, and its notice, with Retry,
// opens with 「中断了」. Every sentence is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const [main] = team;

const mainRows = [
  botMessage('ses_main', 'm_before_ask', 'user', pick('周一的发布，现在还差什么？', 'What is still missing for Monday’s release?'), 9),
  botMessage('ses_main', 'm_before_answer', 'agent', pick('还差一次安全审查，首席安全官今天给结果。', 'One security review. The security officer reports today.'), 8),
  botMessage('ses_main', 'm_ask', 'user', pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 3),
];

const ending = (type: string) => ({ ...botMessage('ses_main', 'm_end', 'system' as never, '', 2), author: 'system' as const, source: 'system' as const, type });
const mainPhone = (name: string, title: string, rows: WorkbenchMessage[], running = false) => ({
  width: 390,
  height: 844,
  status: 'proposed' as const,
  name,
  title: `手机 · 主对话：${title}`,
  route: '/chat/ses_main',
  fixtures: { ...teamFixtures, botStatus: running ? { ses_main: 'running' } : {}, unreadBySession: {}, api: { ...agentsApi, ...botConversationApi(main, team, rows, running), 'POST /api/sessions/ses_main/cancel': { ok: true } } },
  render: () => <PhoneConversation />,
});
const designFrames = frames([
  {
    ...mainPhone('stopping-phone', '刚点了急停', mainRows, true),
    click: ['[data-chat-header] >> role=button[name="{t:workbench.sessionActions}"]', 'role=button[name="{t:chat.stopNow}"]'],
  },
  mainPhone('stopped-phone', '已停止', [...mainRows, ending('turn_stopped')]),
  mainPhone('broken-phone', '连接断了，写了一半', [
    ...mainRows,
    botMessage('ses_main', 'm_half', 'agent', pick('清单有三项：版本说明、安全审查、', 'Three items: the release notes, the security review, '), 2),
    {
      ...botMessage('ses_main', 'm_broken', 'agent', pick('和模型的连接断了。', 'Connection to the model lost.'), 2),
      type: 'notify',
      metadata: { event: 'backend_failure', backend: 'vibey', failure_id: 'turn:demo_broken', turn_id: 'demo_broken' },
    },
  ]),
]);

export default designFrames;
