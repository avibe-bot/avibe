// Global Bot mid-Turn reply (desktop & phone, zh & en, light):
// (1) Settings › Experimental with the instance-wide "Bots reply while working" switch off (default) and on,
// (2) a Bot conversation showing a tagged mid-Turn green reply with the working indicator underneath,
// (3) the same conversation after normal finish (tagged mid-Turn reply + untagged ordinary final reply).
import { Route, Routes } from 'react-router-dom';

import { SettingsExperimentalPage } from '@/components/settings/experimental/SettingsExperimentalPages';
import type { SourceFilterStatus } from '@/components/settings/experimental/sourceFilterApi';
import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import { botConversationApi, IPHONE_17_PRO, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainRunningFixtures, team, teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig, settingsFixtures, settingsPage } from '../settings/fixtures';
import { consolePage } from '../workbench/fixtures';
import { withChatProviders } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const [main] = team;

const desktopConversation = consolePage(
  withChatProviders(
    <Routes>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Routes>,
  ),
);

const sourceFilterOff: SourceFilterStatus = {
  enabled: false,
  mode: 'simple',
  simple: {
    tools: ['web_search', 'web_fetch'],
    model: '',
    effort: null,
    prompt: '',
    on_failure: 'block',
  },
  simple_ready: false,
  x_search_supported: true,
  dir: '/Users/demo/.avibe/hooks/source_filter',
  hooks: {
    before_search: { found: false, last_failure: null, last_block: null },
    after_search: { found: false, last_failure: null, last_block: null },
    before_fetch: { found: false, last_failure: null, last_block: null },
    after_fetch: { found: false, last_failure: null, last_block: null },
    after_read: { found: false, last_failure: null, last_block: null },
    after_bash: { found: false, last_failure: null, last_block: null },
  },
  scope: 'selected',
  session_ids: [],
  selected_sessions: [],
  selected_count: 0,
  eligible_count: 0,
};

const experimentalFixtures = (enabled: boolean) =>
  settingsFixtures({
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/settings/experimental/source-filter': { ok: true, ...sourceFilterOff },
    '/api/settings/experimental/bot-replies': { enabled },
  });

const midTurnReplyMessage = {
  ...botMessage(
    'ses_main',
    'm_mid_reply',
    'agent',
    tText(
      '安全审查刚过，登录流程没有阻塞项，可以按计划上线。',
      'The security review just passed with no blockers on sign-in, so it is clear for launch.',
    ),
    1,
  ),
  metadata: { author_backend: 'vibey', output_id: 'reply:resp_demo:call_demo' },
};

const workingTranscript = [
  botMessage(
    'ses_main',
    'm_task',
    'user',
    tText(
      '帮我整理一下这周的发布清单，把阻塞项和负责人列出来。',
      'Put together this week’s release checklist with blockers and owners.',
    ),
    6,
  ),
  botMessage(
    'ses_main',
    'm_mid_ask',
    'user',
    tText(
      '对了，安全审查那边有结论了吗？',
      'Quick question: did the security review finish?',
    ),
    2,
  ),
  midTurnReplyMessage,
];

const finishedTranscript = [
  ...workingTranscript,
  botMessage(
    'ses_main',
    'm_final_reply',
    'agent',
    tText(
      '发布清单整理好了：\n\n- **欢迎流程改版**：已完成\n- **安全审查**：已通过，无阻塞项\n- **发布公告**：文案待最终确认（负责人：产品经理）',
      'The release checklist is ready:\n\n- **Onboarding refresh**: complete\n- **Security review**: passed, no blockers\n- **Release notes**: waiting on final copy sign-off (owner: Product Manager)',
    ),
    0,
  ),
];

const workingFixtures = {
  ...mainRunningFixtures,
  bots: team,
  api: { ...agentsApi, ...botConversationApi(main, team, workingTranscript, true) },
};

const finishedFixtures = {
  ...teamFixtures,
  bots: team,
  unreadBySession: { ses_cso: 2, ses_demo_cache: 3 },
  api: { ...agentsApi, ...botConversationApi(main, team, finishedTranscript, false) },
};

const renderExperimental = settingsPage('experimental', <SettingsExperimentalPage />);

const designFrames = frames([
  {
    name: 'experimental-off-desktop',
    title: '设置 · 实验性 · 伙伴中途回复关闭（桌面）',
    width: 1440,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/settings/experimental',
    fixtures: experimentalFixtures(false),
    render: renderExperimental,
  },
  {
    name: 'experimental-off-phone',
    title: '设置 · 实验性 · 伙伴中途回复关闭（手机）',
    ...IPHONE_17_PRO,
    themes: ['light'],
    status: 'shipped',
    route: '/settings/experimental',
    fixtures: experimentalFixtures(false),
    render: renderExperimental,
  },
  {
    name: 'experimental-on-desktop',
    title: '设置 · 实验性 · 伙伴中途回复开启（桌面）',
    width: 1440,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/settings/experimental',
    fixtures: experimentalFixtures(true),
    render: renderExperimental,
  },
  {
    name: 'experimental-on-phone',
    title: '设置 · 实验性 · 伙伴中途回复开启（手机）',
    ...IPHONE_17_PRO,
    themes: ['light'],
    status: 'shipped',
    route: '/settings/experimental',
    fixtures: experimentalFixtures(true),
    render: renderExperimental,
  },
  {
    name: 'working-desktop',
    title: '伙伴中途回复 · 带标签的绿色回复下方仍在工作（桌面）',
    width: 1192,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: workingFixtures,
    render: desktopConversation,
  },
  {
    name: 'working-phone',
    title: '伙伴中途回复 · 带标签的绿色回复下方仍在工作（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: workingFixtures,
    render: () => <PhoneConversation />,
  },
  {
    name: 'finished-desktop',
    title: '伙伴中途回复 · 正常结束（中途回复带标签，最终回复不带标签 · 桌面）',
    width: 1192,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: finishedFixtures,
    render: desktopConversation,
  },
  {
    name: 'finished-phone',
    title: '伙伴中途回复 · 正常结束（中途回复带标签，最终回复不带标签 · 手机 390px）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: finishedFixtures,
    render: () => <PhoneConversation />,
  },
]);

export default designFrames;
