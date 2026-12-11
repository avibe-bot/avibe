// Main Bot unavailable states: when the owner's main Bot cannot be opened
// (`main_session_invalid` keeps main in the roster; `main_session_archived` omits it),
// the home shows one status line with no composer or controls, the other Bots remain
// listed and usable in the strip and phone switcher, and the main Bot's own slot cannot
// open a broken conversation silently.
import { Workbench } from '@/components/Workbench';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';

import { frames } from '../../frame';
import { botConversationApi, demoBots, demoProjects, demoSessions, inboxRow, type WorkbenchFixtures } from '../../shell/fixtures';
import { UNANSWERED } from '../../shell/network';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { agentsApi, csoTranscript } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { homeFactsApi, phoneShell, workbenchFixtures } from '../workbench/fixtures';

// The shell adopts the instance's saved language, so an `--lang en` capture needs `/api/config` to match.
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const langConfig = { ...settingsConfig, platforms: { ...settingsConfig.platforms, enabled: ['slack'] }, language: isEn ? 'en' : 'zh' };
const versionFixture = { current: '3.2.13', latest: '3.2.13', has_update: false, error: null };

const [, cso, pm] = demoBots;
const otherBots = [cso, pm];

const readyFacts = { model: true, push: false, computerUse: true, chatApps: true, paired: true };

const sharedInbox = [
  inboxRow('ses_cso', null, '首席安全官', 'avault 依赖里发现 2 个高危漏洞，已整理修复建议和影响范围。', 12, 2),
  inboxRow('ses_pm', null, '产品经理', '需求池按优先级排好了，前三项需要你拍板。', 2),
  inboxRow('ses_demo_cache', 'avibe', '修复中途断缓存', '定位到清理旧工具结果时前缀断开，PR 已开。', 21, 3),
];

const invalidBase: WorkbenchFixtures = {
  projects: demoProjects,
  sessionsByProject: demoSessions,
  bots: demoBots,
  mainBotUnavailable: 'main_session_invalid',
  botStatus: { ses_pm: 'running' },
  unreadBySession: { ses_cso: 2, ses_demo_cache: 3 },
  inboxSessions: sharedInbox,
  api: { '/api/session': { remote: false } },
};

const archivedBase: WorkbenchFixtures = {
  projects: demoProjects,
  sessionsByProject: demoSessions,
  bots: otherBots,
  mainBotUnavailable: 'main_session_archived',
  botStatus: { ses_pm: 'running' },
  unreadBySession: { ses_cso: 2, ses_demo_cache: 3 },
  inboxSessions: sharedInbox,
  api: { '/api/session': { remote: false } },
};

const homeFixtures = (base: WorkbenchFixtures, desktopShell: boolean): WorkbenchFixtures =>
  workbenchFixtures(
    { ...agentsApi, ...homeFactsApi(readyFacts), '/api/config': langConfig, '/api/version': versionFixture },
    { ...base, desktopShell },
  );

const switchInvalidFixtures: WorkbenchFixtures = {
  ...invalidBase,
  unreadBySession: { ses_main: 1, ses_pm: 2, ses_demo_cache: 3 },
  api: { '/api/session': { remote: false }, '/api/config': langConfig, '/api/version': versionFixture, ...agentsApi, ...botConversationApi(cso, demoBots, csoTranscript) },
};

const home = phoneShell('/', <Workbench />);
const sidebar = () => (
  <SidebarColumn>
    <WorkbenchSidebar />
  </SidebarColumn>
);
const openSwitch = ['[data-chat-header] button[aria-haspopup="dialog"]'];
const openFeedback = ['role=button[name="{t:workbench.home.mainBotUnavailableFeedback}"]'];

const designFrames = frames([
  {
    name: 'invalid-desktop',
    title: '首页 · 桌面 1440×900 · main_session_invalid：主伙伴不可用一行提示，侧栏主伙伴置灰禁用，其余伙伴正常',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures(invalidBase, true),
    render: home,
  },
  {
    name: 'invalid-phone',
    title: '首页 · 手机 390×844 · main_session_invalid：主伙伴不可用一行提示，底栏回到新建会话按钮',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures(invalidBase, false),
    render: home,
  },
  {
    name: 'archived-desktop',
    title: '首页 · 桌面 1440×900 · main_session_archived：主伙伴不在列表中，其余伙伴正常',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures(archivedBase, true),
    render: home,
  },
  {
    name: 'archived-phone',
    title: '首页 · 手机 390×844 · main_session_archived：主伙伴不在列表中，底栏回到新建会话按钮',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures(archivedBase, false),
    render: home,
  },
  {
    name: 'strip-invalid',
    title: '侧栏伙伴条 · main_session_invalid：主伙伴置灰禁用不打开，其余两位正常',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: invalidBase,
    render: sidebar,
  },
  {
    name: 'strip-archived',
    title: '侧栏伙伴条 · main_session_archived：仅列出其余两位伙伴与添加',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: archivedBase,
    render: sidebar,
  },
  {
    name: 'switch-invalid-phone',
    title: '手机伙伴切换 · main_session_invalid：主伙伴行置灰禁用，其余伙伴可切换',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/chat/ses_cso',
    click: openSwitch,
    fixtures: switchInvalidFixtures,
    render: () => <PhoneConversation />,
  },
  {
    name: 'feedback-sheet-phone',
    title: '首页反馈问题 · 点按钮打开新建会话面板并预填故障代码与版本，未自动发送',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/',
    click: openFeedback,
    fixtures: homeFixtures(invalidBase, false),
    render: home,
  },
  {
    name: 'feedback-sheet-no-version-phone',
    title: '首页反馈问题 · 版本未知时省略版本字段，仅预填故障代码',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/',
    click: openFeedback,
    fixtures: workbenchFixtures(
      { ...agentsApi, ...homeFactsApi(readyFacts), '/api/config': langConfig, '/api/version': UNANSWERED },
      { ...invalidBase, desktopShell: false },
    ),
    render: home,
  },
]);

export default designFrames;
