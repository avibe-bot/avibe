// Bot mid-Turn reply (desktop 1192px & phone 390px, zh & en):
// (1) the ⋯ menu with "Reply while working" off (default) and on (light & dark, also showing destructive "Reset conversation"),
// (2) a Bot conversation showing an ordinary green mid-Turn reply with the working indicator underneath (light),
// (3) the same conversation after the Turn finishes normally (light).
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainRunningFixtures, team, teamFixtures } from '../../shell/teamFixtures';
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
  botMessage(
    'ses_main',
    'm_mid_reply',
    'agent',
    tText(
      '安全审查刚过，登录流程没有阻塞项，可以按计划上线。',
      'The security review just passed with no blockers on sign-in, so it is clear for launch.',
    ),
    1,
  ),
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

const teamWithReply = (enabled: boolean) =>
  team.map((each) => (each.handle === main.handle ? { ...each, reply_while_working: enabled } : each));

const menuFixtures = (enabled: boolean) => {
  const bots = teamWithReply(enabled);
  const subject = bots[0];
  return {
    ...teamFixtures,
    bots,
    unreadBySession: { ses_cso: 2, ses_demo_cache: 3 },
    api: { ...agentsApi, ...botConversationApi(subject, bots, finishedTranscript, false) },
  };
};

const workingFixtures = (() => {
  const bots = teamWithReply(true);
  const subject = bots[0];
  return {
    ...mainRunningFixtures,
    bots,
    api: { ...agentsApi, ...botConversationApi(subject, bots, workingTranscript, true) },
  };
})();

const finishedFixtures = (() => {
  const bots = teamWithReply(true);
  const subject = bots[0];
  return {
    ...teamFixtures,
    bots,
    unreadBySession: { ses_cso: 2, ses_demo_cache: 3 },
    api: { ...agentsApi, ...botConversationApi(subject, bots, finishedTranscript, false) },
  };
})();

const openMenu = ['role=button[name="{t:workbench.sessionActions}"]'];

const designFrames = frames([
  {
    name: 'menu-off-desktop',
    title: '伙伴中途回复 · 菜单开关关闭（桌面）',
    width: 1192,
    height: 760,
    themes: ['light', 'dark'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: menuFixtures(false),
    click: openMenu,
    render: desktopConversation,
  },
  {
    name: 'menu-off-phone',
    title: '伙伴中途回复 · 菜单开关关闭（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light', 'dark'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: menuFixtures(false),
    click: openMenu,
    render: () => <PhoneConversation />,
  },
  {
    name: 'menu-on-desktop',
    title: '伙伴中途回复 · 菜单开关开启（桌面）',
    width: 1192,
    height: 760,
    themes: ['light', 'dark'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: menuFixtures(true),
    click: openMenu,
    render: desktopConversation,
  },
  {
    name: 'menu-on-phone',
    title: '伙伴中途回复 · 菜单开关开启（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light', 'dark'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: menuFixtures(true),
    click: openMenu,
    render: () => <PhoneConversation />,
  },
  {
    name: 'working-desktop',
    title: '伙伴中途回复 · 绿色气泡下方仍在工作（桌面）',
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
    title: '伙伴中途回复 · 绿色气泡下方仍在工作（手机 390px）',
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
    title: '伙伴中途回复 · 正常结束（桌面）',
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
    title: '伙伴中途回复 · 正常结束（手机 390px）',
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
