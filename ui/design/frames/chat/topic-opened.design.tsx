// The quiet line in a partner's main chat after it opened a topic (`topic_opened`): the title leads into the
// topic; who may not read the topic sees no title. Second frame: phone, a long title.
import { ChatPage } from '@/components/workbench/ChatPage';
import { Route, Routes } from 'react-router-dom';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';
import { consolePage } from '../workbench/fixtures';
import { withChatProviders } from './fixtures';

const [main] = team;
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const opened = (id: string, minutes: number, reference: Record<string, unknown>) => ({
  ...botMessage('ses_main', id, 'agent', pick('开了新话题', 'Opened a new topic'), minutes),
  author: 'system' as const,
  source: null,
  type: 'notify',
  content: { references: [{ kind: 'session' as const, session_id: 'topk7m2x9qf4c', ...reference }] },
  metadata: { event: 'topic_opened', topic_id: 'topk7m2x9qf4c' },
});

const conversation = (...lines: ReturnType<typeof opened>[]) => ({
  ...teamFixtures,
  api: {
    ...agentsApi,
    ...botConversationApi(main, team, [
      ...mainTranscript,
      botMessage('ses_main', 'm_ask', 'user', pick('画画的事你单独开个话题跟我说吧。', 'Open a topic of its own for the drawing.'), 4),
      ...lines,
    ]),
  },
});

export default frames([
  {
    name: 'desktop',
    title: '开了新话题 · 标题通往话题；读不了那个话题的人看不到标题（桌面）',
    width: 1192,
    height: 760,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: conversation(
      opened('m_opened', 3, { title: pick('画画', 'Drawing'), openable: true }),
      opened('m_opened_private', 2, { openable: false }),
    ),
    render: consolePage(withChatProviders(<Routes><Route path="/chat/:sessionId" element={<ChatPage />} /></Routes>)),
  },
  {
    name: 'phone-long-title',
    title: '开了新话题 · 长标题（手机 390px）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: conversation(opened('m_opened', 3, {
      title: pick('给孩子画的十二张节气小卡片，从立春开始', 'Twelve little cards of the seasons for the children, from the first day of spring'),
      openable: true,
    })),
    render: () => <PhoneConversation />,
  },
]);
