// Quiet partner profile-change line (`bot_profile_changed`, desktop & phone 390px):
// renders server-provided text as muted copy without bell/label/buttons, and does not
// fold a preceding failure notice (keeping Retry visible).
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';
import { consolePage } from '../workbench/fixtures';
import { withChatProviders } from './fixtures';

const [main] = team;

const desktopConversation = consolePage(
  withChatProviders(
    <Routes>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Routes>,
  ),
);

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const turnId = 'turn_profile_change_demo';
const transcript = [
  ...mainTranscript,
  botMessage('ses_main', 'm_ask', 'user', pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 3),
  {
    ...botMessage(
      'ses_main',
      'm_fail',
      'agent',
      pick('模型服务暂时不可用，这一轮没有完成。', 'The model service was unavailable; this turn did not finish.'),
      2,
    ),
    author: 'agent' as const,
    source: 'agent' as const,
    type: 'notify',
    metadata: {
      event: 'backend_failure',
      backend: 'vibey',
      failure_id: `turn:${turnId}`,
      turn_id: turnId,
    },
  },
  {
    ...botMessage(
      'ses_main',
      'm_profile_changed',
      'agent',
      pick('产品经理把名字从「歪比」改成了「主伙伴」，并换了头像', 'Product manager changed the name from "Vibey" to "Main partner" and the picture'),
      1,
    ),
    author: 'system' as const,
    source: 'system' as const,
    type: 'notify',
    metadata: { event: 'bot_profile_changed' },
  },
];

const fixtures = {
  ...teamFixtures,
  api: { ...agentsApi, ...botConversationApi(main, team, transcript) },
};

const designFrames = frames([
  {
    name: 'after-failure-desktop',
    title: '伙伴改名/换头像提示 · 跟在失败提示后（桌面）',
    width: 1192,
    height: 760,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures,
    render: desktopConversation,
  },
  {
    name: 'after-failure-phone',
    title: '伙伴改名/换头像提示 · 跟在失败提示后（手机 390px）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures,
    render: () => <PhoneConversation />,
  },
]);

export default designFrames;
