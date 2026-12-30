// Quiet topic lifecycle lines in a partner's main chat (`topic_opened` / `topic_ended`):
// person-first attribution (you, partner, other manager), clickable title for authorized readers,
// no title/link for unauthorized readers, and phone wrapping on a long title.
import { ChatPage } from '@/components/workbench/ChatPage';
import { Route, Routes } from 'react-router-dom';

import type { WorkbenchMessage } from '@/lib/apiClient/types/sessions';
import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';
import { consolePage } from '../workbench/fixtures';
import { withChatProviders } from './fixtures';

const [main] = team;
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const lifecycleLine = (
  id: string,
  minutes: number,
  event: 'topic_opened' | 'topic_ended',
  topicActor?: NonNullable<WorkbenchMessage['topic_actor']>,
  title?: string,
) => ({
  ...botMessage(
    'ses_main',
    id,
    'agent',
    event === 'topic_ended' ? pick('结束了话题', 'Ended a topic') : pick('开了新话题', 'Opened a new topic'),
    minutes,
  ),
  author: 'system' as const,
  source: null,
  type: 'notify',
  ...(topicActor ? { topic_actor: topicActor } : {}),
  content: { references: title ? [{ kind: 'session' as const, session_id: 'topk7m2x9qf4c', title, openable: true }] : [] },
  metadata: {
    event,
    ...(topicActor ? { actor_kind: topicActor.kind === 'partner' ? 'partner' : 'person' } : {}),
  },
});

const conversation = (...lines: ReturnType<typeof lifecycleLine>[]) => ({
  ...teamFixtures,
  api: {
    ...agentsApi,
    ...botConversationApi(main, team, [
      ...mainTranscript,
      botMessage('ses_main', 'm_ask', 'user', pick('画画的事你单独开个话题跟我说吧。', 'Open a topic of its own for the drawing.'), 6),
      ...lines,
    ]),
  },
});

const designFrames = frames([
  {
    name: 'desktop',
    title: '开了/结束了话题 · 你、伙伴、他人、无标题降级（桌面）',
    width: 1192,
    height: 760,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: conversation(
      lifecycleLine('m_partner_open', 5, 'topic_opened', { kind: 'partner', name: main.display_name, handle: main.handle }, pick('画画', 'Drawing')),
      lifecycleLine('m_you_open', 4, 'topic_opened', { kind: 'you' }, pick('节气卡片', 'Season cards')),
      lifecycleLine('m_other_open_private', 3, 'topic_opened', { kind: 'person', name: 'Alex' }),
      lifecycleLine('m_you_end', 2, 'topic_ended', { kind: 'you' }, pick('画画', 'Drawing')),
      lifecycleLine('m_other_end_private', 1, 'topic_ended', { kind: 'person', name: 'Alex' }),
    ),
    render: consolePage(withChatProviders(<Routes><Route path="/chat/:sessionId" element={<ChatPage />} /></Routes>)),
  },
  {
    name: 'phone-long-title',
    title: '开了/结束了话题 · 带人名的长标题（手机 390px）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: conversation(
      lifecycleLine(
        'm_partner_open_long',
        3,
        'topic_opened',
        { kind: 'partner', name: main.display_name, handle: main.handle },
        pick('给孩子画的十二张节气小卡片，从立春开始', 'Twelve little cards of the seasons for the children, from the first day of spring'),
      ),
      lifecycleLine(
        'm_other_end_long',
        2,
        'topic_ended',
        { kind: 'person', name: 'Alex' },
        pick('给孩子画的十二张节气小卡片，从立春开始', 'Twelve little cards of the seasons for the children, from the first day of spring'),
      ),
    ),
    render: () => <PhoneConversation />,
  },
]);

export default designFrames;
