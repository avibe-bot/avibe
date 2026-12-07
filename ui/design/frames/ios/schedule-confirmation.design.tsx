// Approved 2026-12-07 (owner): Inbox unified pending requests (Vault + iOS alarm/reminder)
// paired with the compact native iOS bottom confirmation sheet.
// `inbox-pending` draws the shipped InboxPage + VaultPendingRequests; the native SwiftUI sheet
// stand-in lives in kit/ios-schedule-confirmation.tsx.
import type { PendingDeviceRequest } from '@/context/ApiContext';
import { InboxPage } from '@/components/workbench/InboxPage';
import { VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS } from '@/lib/vaultPendingRequests';
import zh from '@/i18n/zh.json';
import { frames } from '../../frame';
import { botConversationApi, inboxRow, IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { PhoneConversation, PhoneScreen, ShippedTabBar } from '../../shell/PhoneScreen';
import { agentsApi, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsConfig } from '../settings/fixtures';
import { accessRequest, provisionRequest, vaultApi, vaultFixtures } from '../vault/fixtures';
import { ScheduleConfirmSheet } from '../../kit/ios-schedule-confirmation';

const [main] = team;
const B_SHELL = { ...IOS_APP_CAPABILITIES, instancePresentation: 1, deviceOpenRequest: 1 };

const chatFixtures = {
  ...teamFixtures,
  nativeShell: B_SHELL,
  nativeInstanceName: 'alex',
  copy: copyFor(zh),
  api: {
    ...agentsApi,
    ...botConversationApi(main, team, mainTranscript),
  },
};

const pendingDeviceRequests: PendingDeviceRequest[] = [
  {
    id: 'dreq_alarm_demo',
    operation: 'alarm.create',
    kind: 'alarm',
    title: 'Avibe 闹钟测试',
    fire_at: '2099-12-07T04:40:00Z',
    time_zone: 'Asia/Shanghai',
    device_id: 'dev_iphone17pro',
    device_name: 'iPhone 17 Pro',
    state: 'waiting_for_device',
    created_at: '2026-12-07T04:28:00Z',
    expires_at: '2099-12-07T04:40:00Z',
    session: {
      id: 'ses_main',
      title: '奶酪包',
      label: '奶酪包',
      platform: 'avibe',
      scope_kind: 'bot',
      is_workbench: true,
    },
  },
  {
    id: 'dreq_reminder_demo',
    operation: 'reminder.create',
    kind: 'reminder',
    title: 'Avibe 提醒测试',
    fire_at: '2099-12-07T04:35:00Z',
    time_zone: 'Asia/Shanghai',
    device_id: 'dev_iphone17pro',
    device_name: 'iPhone 17 Pro',
    state: 'waiting_for_user',
    created_at: '2026-12-07T04:27:00Z',
    expires_at: '2099-12-07T04:35:00Z',
    session: {
      id: 'ses_main',
      title: '奶酪包',
      label: '奶酪包',
      platform: 'avibe',
      scope_kind: 'bot',
      is_workbench: true,
    },
  },
];

const inboxRows = [
  inboxRow('ses_cso', null, '首席安全官', 'avault 依赖检查已完成，没有新的高危项。', 6, 1),
];

const inboxFixtures = vaultFixtures(
  {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [provisionRequest, accessRequest] }),
    '/api/devices/requests/pending': { requests: pendingDeviceRequests },
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/session': { remote: true, authenticated: true, email: 'cyh@example.com' },
  },
  {
    ...teamFixtures,
    inboxSessions: inboxRows,
    unreadBySession: { ses_cso: 1 },
    nativeShell: B_SHELL,
    nativeInstanceName: 'alex',
    copy: copyFor(zh),
    storage: {
      [VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox]: JSON.stringify({ state: 'open' }),
    },
  },
);

const designFrames = frames([
  {
    name: 'inbox-pending',
    title: '收件箱 · 待处理请求统一卡片（闹钟 + 提醒 + Vault）',
    ...IPHONE_17_PRO,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/inbox',
    fixtures: inboxFixtures,
    render: () => (
      <PhoneScreen tabBar={<ShippedTabBar inboxBadge={5} />}>
        <InboxPage onOpenSearch={() => {}} />
      </PhoneScreen>
    ),
  },
  {
    name: 'sheet-alarm',
    title: '新版原生底部 Sheet · 闹钟',
    ...IPHONE_17_PRO,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/chat/ses_main',
    fixtures: chatFixtures,
    render: () => (
      <ScheduleConfirmSheet
        kind="alarm"
        title="Avibe 闹钟测试"
        time="12:40"
        dateLabel="今天 · 12月7日 周一"
        instanceName="alex"
        underneath={<PhoneConversation />}
      />
    ),
  },
  {
    name: 'sheet-reminder',
    title: '新版原生底部 Sheet · 提醒事项',
    ...IPHONE_17_PRO,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/chat/ses_main',
    fixtures: chatFixtures,
    render: () => (
      <ScheduleConfirmSheet
        kind="reminder"
        title="Avibe 提醒测试"
        time="12:35"
        dateLabel="今天 · 12月7日 周一"
        instanceName="alex"
        underneath={<PhoneConversation />}
      />
    ),
  },
  {
    name: 'sheet-cross-tz',
    title: '新版原生底部 Sheet · 跨时区高亮提示',
    ...IPHONE_17_PRO,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/chat/ses_main',
    fixtures: chatFixtures,
    render: () => (
      <ScheduleConfirmSheet
        kind="alarm"
        title="和纽约团队同步发布"
        time="23:40"
        dateLabel="12月6日 周日"
        instanceName="alex"
        crossTimezoneLabel="纽约 · UTC-5"
        underneath={<PhoneConversation />}
      />
    ),
  },
]);

export default designFrames;
