// Avibe browser extension (#2613, 3.2.11 groundwork): design frames covering install & link,
// Settings › Devices row and disconnect, chat hand-over request, extension popup (first-time with
// one-time sentence, active with take-back), Avibe tab group marker (tab-group scope, no per-site
// bar), chat execution steps with device & site, and taking back / Session ending.
//
// Real shipped Avibe components are used for every Avibe surface (`DesktopScreen`, `SettingsLayout`,
// `DevicesPageView`, `ChatPage`); Chrome's own chrome and the sample signed-in billing page are
// faithful mock-ups in `kit/device-browser.tsx`.
import { Route, Routes } from 'react-router-dom';

import { DevicesPageView } from '@/components/devices/DevicesPageView';
import type { Device, DeviceActivity, Reach } from '@/components/devices/types';
import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import {
  BrowserDeviceDetailDialog,
  BrowserHandoverPill,
  ChromeBrowserWindow,
  ChromeInstallDialogPage,
  type ChromeTabItem,
  ExtensionLinkCard,
  ExtensionPopup,
  InvoicePageMock,
  MailOutsidePageMock,
} from '../../kit/device-browser';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { agentsApi, mainRunningFixtures } from '../../shell/teamFixtures';
import {
  activityGroup,
  agentSays,
  at,
  chatFixtures,
  chatRoute,
  narration,
  toolCall,
  userSays,
  withChatProviders,
} from '../chat/fixtures';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import { consolePage, homeFactsApi, workbenchFixtures } from '../workbench/fixtures';

const isEn =
  typeof window !== 'undefined' &&
  new URLSearchParams(window.location.search).get('lang') === 'en';
const t2 = (zh: string, en: string) => (isEn ? en : zh);

const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const DAY = 24 * 60;
const ACCOUNT = 'alex@example.test';
const HOST = 'alex-app.avibe.bot';

// ----- Settings › Devices fixtures -----

const reachOn: Extract<Reach, { state: 'on' }> = {
  state: 'on',
  host: HOST,
  account: ACCOUNT,
  tunnel: 'up',
  ms: 42,
  direct: true,
};

const deviceList: Device[] = [
  {
    id: 'host',
    group: 'mine',
    kind: 'host',
    name: t2('Alex 的 Mac Studio', "Alex's Mac Studio"),
    client: { kind: 'runtime', version: '3.2.11', platform: 'macOS' },
    self: true,
    functions: [
      { kind: 'computerUse', status: 'ready' },
      { kind: 'notifications', on: true, canChange: true },
    ],
  },
  {
    id: 'chrome-ext',
    group: 'mine',
    kind: 'browser',
    name: t2('MacBook 上的 Chrome', 'Chrome on MacBook'),
    account: ACCOUNT,
    client: {
      kind: 'browser',
      version: t2('扩展 0.1.0', 'ext 0.1.0'),
      platform: 'macOS',
    },
    online: {},
    signedInAt: ago(28),
    functions: [],
  },
  {
    id: 'iphone',
    group: 'mine',
    kind: 'iphone',
    name: 'iPhone 16 Pro',
    account: ACCOUNT,
    client: { kind: 'app', version: '3.2.11', platform: 'iOS 26.1' },
    online: { path: 'punched', family: 'ipv6', ms: 34 },
    signedInAt: ago(6 * DAY),
    functions: [
      { kind: 'notifications', on: true, canChange: true },
      { kind: 'schedule', on: true, canChange: true },
    ],
  },
];

const deviceActivity: DeviceActivity[] = [
  {
    id: 'da1',
    deviceId: 'chrome-ext',
    at: ago(28),
    device: t2('MacBook 上的 Chrome', 'Chrome on MacBook'),
    event: { kind: 'signedIn' },
  },
  {
    id: 'da2',
    deviceId: 'iphone',
    at: ago(540),
    device: 'iPhone 16 Pro',
    event: { kind: 'alarmCreated', label: t2('07:30 起床', '07:30 Wake up'), confirmed: true },
  },
];

const devicesRoute = '/settings/remote-access';
const devicesFixtures = settingsFixtures();
const mockFixtures = { bots: [], api: { '/api/session': { remote: false } } };

// ----- Chat fixtures -----

const invoiceSession = {
  title: t2('上月云服务发票', "Last month's cloud invoice"),
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gpt-6-astra',
};

const askInvoice = userSays(
  t2(
    '帮我把上个月的云服务发票下载下来，记一下金额。',
    "Download last month's cloud invoice for me and note the total.",
  ),
  6,
);

const agentAskTab = agentSays(
  t2(
    '请在 MacBook 的 Chrome 里，把要用的标签页交给我。点地址栏右侧的 Avibe 图标，选择「交给 Avibe」即可。',
    'In Chrome on your MacBook, share the tab you want me to use. Click the Avibe icon next to the address bar and choose "Share with Avibe".',
  ),
  5.5,
);

const browserSteps = [
  narration(
    t2(
      '已收到 MacBook 上的 Chrome 交出的「Avibe」标签页分组，先看账单列表。',
      'Received the "Avibe" tab group from Chrome on MacBook. Checking the invoice list first.',
    ),
    4.5,
  ),
  toolCall(
    'browser.snapshot',
    {
      device: t2('MacBook 上的 Chrome', 'Chrome on MacBook'),
      site: 'billing.acme.com',
      target: t2('发票列表', 'Invoices list'),
    },
    4.3,
  ),
  toolCall(
    'browser.click',
    {
      device: t2('MacBook 上的 Chrome', 'Chrome on MacBook'),
      site: 'billing.acme.com',
      target: t2('2026 年 10 月 · PDF', 'October 2026 · PDF'),
    },
    4.1,
  ),
  toolCall(
    'browser.open',
    {
      device: t2('MacBook 上的 Chrome', 'Chrome on MacBook'),
      site: 'cdn.acme.com',
      target: 'INV-2026-1042.pdf',
    },
    3.9,
  ),
  toolCall(
    'browser.screenshot',
    {
      device: t2('MacBook 上的 Chrome', 'Chrome on MacBook'),
      site: 'cdn.acme.com',
      target: t2('核对发票金额', 'Verify invoice total'),
    },
    3.7,
  ),
];

const agentDoneReply = agentSays(
  t2(
    '已在 **MacBook 上的 Chrome** 打开 10 月发票（`billing.acme.com` → `cdn.acme.com`）：\n\n- 发票号：`INV-2026-1042`\n- 账期：2026 年 10 月\n- 金额：**$148.20**（已支付）\n\n需要的话可以收回标签页，或直接结束这个会话。',
    'Opened October\'s invoice in **Chrome on MacBook** (`billing.acme.com` → `cdn.acme.com`):\n\n- Invoice: `INV-2026-1042`\n- Period: October 2026\n- Total: **$148.20** (Paid)\n\nYou can take the tab group back now, or end this Session.',
  ),
  3.5,
);

const userEndConfirm = userSays(t2('好了，谢谢。', 'Got it, thanks.'), 2);
const agentEndedReply = agentSays(
  t2(
    '已收回 **MacBook 上的 Chrome** 的「Avibe」标签页分组，这个会话不再访问浏览器。',
    'Released the "Avibe" tab group on **Chrome on MacBook**. This Session no longer has browser access.',
  ),
  1.8,
);

const chatAskFixtures = chatFixtures({
  session: invoiceSession,
  messages: [askInvoice, agentAskTab],
});

const chatStepsFixtures = chatFixtures({
  session: invoiceSession,
  ui: { show_agent_activity: true },
  messages: [askInvoice, agentAskTab, agentDoneReply],
  activity: [
    activityGroup('grp_browser_steps', agentDoneReply, browserSteps, {
      duration_ms: 18_000,
    }),
  ],
});

const chatEndedFixtures = chatFixtures({
  session: {
    ...invoiceSession,
    status: 'archived',
    updated_at: at(1.8),
  },
  ui: { show_agent_activity: true },
  messages: [askInvoice, agentAskTab, agentDoneReply, userEndConfirm, agentEndedReply],
  activity: [
    activityGroup('grp_browser_ended', agentDoneReply, browserSteps, {
      duration_ms: 18_000,
    }),
  ],
});

const openChip = 'button[title="{t:chat.agentActivity.expand}"] >> nth=0';

const chatPageWithPill = (mode?: 'waiting' | 'active') =>
  consolePage(
    withChatProviders(
      <div className="relative h-full">
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
        {mode && <BrowserHandoverPill mode={mode} />}
      </div>,
    ),
  );

// ----- Chrome tab sets -----

const tabsWebStore: ChromeTabItem[] = [
  { id: 't1', title: t2('收件箱 · Mail', 'Inbox · Mail'), icon: 'mail' },
  { id: 't2', title: t2('Avibe - Chrome 应用商店', 'Avibe - Chrome Web Store'), active: true },
];

const tabsInstall: ChromeTabItem[] = [
  { id: 't1', title: t2('收件箱 · Mail', 'Inbox · Mail'), icon: 'mail' },
  { id: 't2', title: 'Avibe · alex', icon: 'avibe', active: true },
];

const tabsBeforeShare: ChromeTabItem[] = [
  { id: 't1', title: t2('收件箱 · Mail', 'Inbox · Mail'), icon: 'mail' },
  { id: 't2', title: t2('账单与发票 · Acme', 'Billing & Invoices · Acme'), icon: 'invoice', active: true },
];

const tabsActiveGroup: ChromeTabItem[] = [
  { id: 't1', title: t2('收件箱 · Mail', 'Inbox · Mail'), icon: 'mail' },
  { id: 't2', title: t2('个人网银', 'Personal Banking'), icon: 'bank' },
  {
    id: 't3',
    title: t2('账单与发票 · Acme', 'Billing & Invoices · Acme'),
    icon: 'invoice',
    active: true,
    inAvibeGroup: true,
  },
  {
    id: 't4',
    title: t2('发票 #2026-10.pdf', 'Invoice #2026-10.pdf'),
    icon: 'pdf',
    inAvibeGroup: true,
  },
];

const tabsOutsideActive: ChromeTabItem[] = [
  { id: 't1', title: t2('收件箱 · Mail', 'Inbox · Mail'), icon: 'mail', active: true },
  { id: 't2', title: t2('个人网银', 'Personal Banking'), icon: 'bank' },
  {
    id: 't3',
    title: t2('账单与发票 · Acme', 'Billing & Invoices · Acme'),
    icon: 'invoice',
    inAvibeGroup: true,
  },
  {
    id: 't4',
    title: t2('发票 #2026-10.pdf', 'Invoice #2026-10.pdf'),
    icon: 'pdf',
    inAvibeGroup: true,
  },
];

const tabsTakenBack: ChromeTabItem[] = [
  { id: 't1', title: t2('收件箱 · Mail', 'Inbox · Mail'), icon: 'mail' },
  { id: 't2', title: t2('个人网银', 'Personal Banking'), icon: 'bank' },
  { id: 't3', title: t2('账单与发票 · Acme', 'Billing & Invoices · Acme'), icon: 'invoice', active: true },
  { id: 't4', title: t2('发票 #2026-10.pdf', 'Invoice #2026-10.pdf'), icon: 'pdf' },
];

const designFrames = frames([
  {
    name: '00-chrome-install-dialog',
    title: '安装 · Chrome 原生权限弹窗：如实显示“读取和更改您在所有网站上的所有数据”，不做淡化',
    width: 1280,
    height: 760,
    status: 'proposed',
    themes: ['light', 'dark'],
    fixtures: mockFixtures,
    render: () => (
      <ChromeBrowserWindow
        url="https://chromewebstore.google.com/detail/avibe"
        tabs={tabsWebStore}
        extensionState="idle"
      >
        <ChromeInstallDialogPage />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '01-install-link',
    title: '连接 · 已登录的 Avibe 页面认出扩展，点一下交出连接凭证，扩展里无需另行登录',
    width: 1440,
    height: 900,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/',
    fixtures: workbenchFixtures(
      {
        ...agentsApi,
        ...homeFactsApi({ model: true, push: false, computerUse: true, chatApps: true, paired: true }),
        '/api/session': { remote: true, authenticated: true, email: ACCOUNT },
      },
      mainRunningFixtures,
    ),
    render: () => (
      <ChromeBrowserWindow
        url={`https://${HOST}/`}
        tabs={tabsInstall}
        extensionState="new"
      >
        <DesktopScreen
          overlay={
            <div className="absolute right-4 top-3 z-20">
              <ExtensionLinkCard instanceName="alex" account={ACCOUNT} />
            </div>
          }
        />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '02-settings-devices',
    title: '设置 › 设备 · 「我的设备」里多一行「MacBook 上的 Chrome」',
    width: 1440,
    height: 860,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: devicesRoute,
    fixtures: devicesFixtures,
    render: settingsPage(
      'remote-access',
      <DevicesPageView
        reach={reachOn}
        devices={deviceList}
        activity={deviceActivity}
        viewerAccount={ACCOUNT}
        bulk="all_remote"
      />,
    ),
  },
  {
    name: '03-settings-devices-disconnect',
    title: '设置 › 设备 · 点开「MacBook 上的 Chrome」详情与断开连接',
    width: 1440,
    height: 860,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: devicesRoute,
    fixtures: devicesFixtures,
    render: settingsPage(
      'remote-access',
      <>
        <DevicesPageView
          reach={reachOn}
          devices={deviceList}
          activity={deviceActivity}
          viewerAccount={ACCOUNT}
          bulk="all_remote"
        />
        <BrowserDeviceDetailDialog />
      </>,
    ),
  },
  {
    name: '04-chat-ask-handover',
    title: '聊天 · Agent 请用户在 MacBook 的 Chrome 里交出标签页，等待交接',
    width: 1192,
    height: 760,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: chatRoute(),
    fixtures: chatAskFixtures,
    render: chatPageWithPill('waiting'),
  },
  {
    name: '05-popup-first-time',
    title: '扩展弹窗 · 第一次交出：一句平实的话（只说一次）+ 说明 Chrome 顶部提示条与取消按钮',
    width: 800,
    height: 620,
    status: 'proposed',
    themes: ['light', 'dark'],
    fixtures: mockFixtures,
    render: () => (
      <ChromeBrowserWindow
        url="https://billing.acme.com/invoices"
        tabs={tabsBeforeShare}
        extensionState="idle"
        extensionPressed
        popup={<ExtensionPopup mode="first-time" instanceName="alex" />}
      >
        <InvoicePageMock />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '06-tab-group-active',
    title: '浏览器（分组内标签页）· 品牌绿「Avibe」分组、扩展标记，以及 Chrome 不可隐藏的浏览器级调试提示条',
    width: 1280,
    height: 760,
    status: 'proposed',
    themes: ['light', 'dark'],
    fixtures: mockFixtures,
    render: () => (
      <ChromeBrowserWindow
        url="https://billing.acme.com/invoices"
        tabs={tabsActiveGroup}
        extensionState="active"
        debuggingBar
      >
        <InvoicePageMock highlightRow />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '06b-outside-tab-bar',
    title: '浏览器（分组外标签页）· 切到组外的个人邮箱标签页，Chrome 顶部调试提示条仍然显示，页面本身不受影响',
    width: 1280,
    height: 760,
    status: 'proposed',
    themes: ['light', 'dark'],
    fixtures: mockFixtures,
    render: () => (
      <ChromeBrowserWindow
        url="https://mail.example.test/inbox"
        tabs={tabsOutsideActive}
        extensionState="active"
        debuggingBar
      >
        <MailOutsidePageMock />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '07-popup-active-take-back',
    title: '扩展弹窗 · 使用中：列出分组内标签页与「收回」，如实呈现下方 Chrome 调试提示条',
    width: 800,
    height: 620,
    status: 'proposed',
    themes: ['light', 'dark'],
    fixtures: mockFixtures,
    render: () => (
      <ChromeBrowserWindow
        url="https://billing.acme.com/invoices"
        tabs={tabsActiveGroup.slice(2)}
        extensionState="active"
        extensionPressed
        debuggingBar
        popup={<ExtensionPopup mode="active" instanceName="alex" />}
      >
        <InvoicePageMock highlightRow />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '08-chat-steps',
    title: '聊天 · 执行过程展开：每一步清楚标出设备与网站',
    width: 1192,
    height: 920,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: chatRoute(),
    fixtures: chatStepsFixtures,
    click: [openChip],
    render: chatPageWithPill('active'),
  },
  {
    name: '09-browser-taken-back',
    title: '浏览器 · 收回后：「Avibe」分组与图标标记立刻消失，标签页恢复普通状态',
    width: 1280,
    height: 620,
    status: 'proposed',
    themes: ['light', 'dark'],
    fixtures: mockFixtures,
    render: () => (
      <ChromeBrowserWindow
        url="https://billing.acme.com/invoices"
        tabs={tabsTakenBack}
        extensionState="idle"
        extensionPressed
        popup={<ExtensionPopup mode="taken-back" instanceName="alex" />}
      >
        <InvoicePageMock />
      </ChromeBrowserWindow>
    ),
  },
  {
    name: '10-chat-session-ended',
    title: '聊天 · 收回与会话结束：归档只读，已收回标签页分组',
    width: 1192,
    height: 820,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: chatRoute(),
    fixtures: chatEndedFixtures,
    render: chatPageWithPill(),
  },
]);

export default designFrames;
