// Open `@` mention picker in a partner's chat with the Contacts (通讯录) group
// between local partners and enabled Agents — covering an Avibe friend (`Sam`
// `pm@example`), a partner on one of his own other Avibes (`歪比 · sample`
// `wai@sample`), an ordinary email contact (`Alice` `alice@example.com`), and an
// unnamed address (`ops@sandbox`), plus resulting contact chips in the transcript.
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';
import { consolePage } from '../workbench/fixtures';
import { at, withChatProviders } from './fixtures';

const frameBots = team.slice(0, 2);
const [main] = frameBots;
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const friendsFixture = {
  cannot_check: false,
  ordinary: true,
  friends: [
    {
      id: 'fr_sam',
      avibe: 'example',
      address: 'pm@example',
      name: 'Sam',
      named: true,
      remark: null,
      since: at(240),
      state: 'friend',
      added_by: { kind: 'owner', bot: null },
      key_changed: null,
      same_owner: false,
      key_since: at(240),
      last: at(12),
      with: [{ bot: 'main', name: main.display_name, letters: 6, last: at(12) }],
    },
    {
      id: 'fr_alice',
      avibe: 'example.com',
      address: 'alice@example.com',
      name: 'Alice',
      named: true,
      remark: null,
      since: at(180),
      state: 'friend',
      added_by: { kind: 'owner', bot: null },
      key_changed: null,
      same_owner: null,
      key_since: null,
      outside: { proof: 'domain' },
      last: at(35),
      with: [{ bot: 'main', name: main.display_name, letters: 2, last: at(35) }],
    },
    {
      id: 'fr_sandbox',
      avibe: 'sandbox',
      address: 'ops@sandbox',
      name: null,
      named: false,
      remark: null,
      since: at(90),
      state: 'friend',
      added_by: { kind: 'owner', bot: null },
      key_changed: null,
      same_owner: false,
      key_since: at(90),
      last: null,
      with: [],
    },
  ],
  own: [
    {
      id: 'own_sample',
      avibe: 'sample',
      since: at(360),
      last: at(20),
      state: 'friend',
      key_changed: null,
      friend: false,
      names: [
        {
          name: 'wai',
          display: pick('歪比', 'Vibey'),
          called: null,
          remark: null,
          last: at(20),
          with: [{ bot: 'main', name: main.display_name, letters: 4, last: at(20) }],
        },
      ],
    },
  ],
  requests: [],
  proposals: [],
  sent: [],
  blocked: [],
};

const messages = [
  {
    ...botMessage(
      'ses_main',
      'm_contact_ask',
      'user',
      pick(
        '给 @<mail:pm@example> 和 @<mail:wai@sample> 各发一封信，同步一下今天发版的时间窗口。',
        'Send a letter to @<mail:pm@example> and @<mail:wai@sample> with today’s release window.',
      ),
      8,
    ),
    content: {
      references: [
        { kind: 'mail' as const, address: 'pm@example', display_name: 'Sam' },
        { kind: 'mail' as const, address: 'wai@sample', display_name: pick('歪比 · sample', 'Vibey · sample') },
      ],
    },
  },
  {
    ...botMessage(
      'ses_main',
      'm_contact_reply',
      'agent',
      pick(
        '好的，我先给 @<mail:pm@example> 和 @<mail:wai@sample> 发信，有回复马上转给你。',
        'On it — I’ll write to @<mail:pm@example> and @<mail:wai@sample> now and pass along their replies.',
      ),
      6,
    ),
    content: {
      references: [
        { kind: 'mail' as const, address: 'pm@example', display_name: 'Sam' },
        { kind: 'mail' as const, address: 'wai@sample', display_name: pick('歪比 · sample', 'Vibey · sample') },
      ],
    },
  },
];

const baseConvApi = botConversationApi(main, frameBots, messages);
const baseBootstrap = baseConvApi['/api/sessions/ses_main/bootstrap'] as Record<string, unknown>;
const vibeyAgent = {
  id: 'agent_vibey',
  name: 'vibey',
  backend: 'vibey',
  enabled: true,
  archived: false,
  source: 'builtin',
  model: 'gpt-6-astra',
  reasoning_effort: 'high',
  description: 'Default Agent for the Vibey backend.',
  bot: null,
};

const pickerFixtures = {
  ...teamFixtures,
  bots: frameBots,
  letters: true,
  api: {
    ...agentsApi,
    '/api/agents': {
      ok: true,
      default_agent_name: 'vibey',
      agents: [
        vibeyAgent,
        ...frameBots.map((each) => ({
          id: `agent_${each.handle}`,
          name: each.agent_name,
          backend: 'vibey',
          enabled: true,
          archived: false,
          source: each.builtin ? 'builtin' : 'user',
          model: 'gpt-6-astra',
          reasoning_effort: 'high',
          description: each.role,
          bot: { handle: each.handle, display_name: each.display_name, builtin: each.builtin },
        })),
      ],
    },
    ...baseConvApi,
    '/api/sessions/ses_main/bootstrap': {
      ...baseBootstrap,
      agents: [vibeyAgent, ...((baseBootstrap.agents as unknown[]) ?? [])],
    },
    '/api/mail/friends': friendsFixture,
  },
};

const openAtPicker = [{ fill: '[contenteditable="true"]', text: '@' }];

const desktopView = consolePage(
  withChatProviders(
    <Routes>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Routes>,
  ),
);

const designFrames = frames([
  {
    name: 'desktop',
    title: '输入框 · @ 提及通讯录联系人 · 桌面',
    width: 1192,
    height: 760,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: pickerFixtures,
    click: openAtPicker,
    wait: 300,
    render: desktopView,
  },
  {
    name: 'phone',
    title: '输入框 · @ 提及通讯录联系人 · 手机 390',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: pickerFixtures,
    click: openAtPicker,
    wait: 300,
    render: () => <PhoneConversation />,
  },
]);

export default designFrames;
