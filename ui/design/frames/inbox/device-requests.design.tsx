// Shipped Inbox pending requests section unifying iOS alarm/reminder requests with Vault requests.
import type { PendingDeviceRequest } from '@/context/ApiContext';
import { InboxPage } from '@/components/workbench/InboxPage';
import { VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS } from '@/lib/vaultPendingRequests';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { frames } from '../../frame';
import { inboxRow, IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { PhoneScreen, ShippedTabBar } from '../../shell/PhoneScreen';
import { agentsApi, teamFixtures } from '../../shell/teamFixtures';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsConfig } from '../settings/fixtures';
import { accessRequest, provisionRequest, vaultApi, vaultFixtures } from '../vault/fixtures';

const B_SHELL = { ...IOS_APP_CAPABILITIES, instancePresentation: 1, deviceOpenRequest: 1 };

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
    '/api/devices/requests/pending': {
      requests: pendingDeviceRequests,
      current_device_id: 'dev_iphone17pro',
    },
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

const narrowEnDeviceRequests: PendingDeviceRequest[] = [
  {
    id: 'dreq_qa_reminder',
    operation: 'reminder.create',
    kind: 'reminder',
    title: 'QA Standup Reminder',
    fire_at: '2026-12-07T00:47:00Z',
    time_zone: 'Asia/Shanghai',
    device_id: 'dev_other_iphone',
    device_name: 'iPhone',
    state: 'waiting_for_device',
    created_at: '2026-12-07T00:28:00Z',
    expires_at: '2099-12-07T04:40:00Z',
    session: {
      id: 'ses_qa_standup',
      title: 'QA Standup Sync',
      label: 'QA Standup Sync',
      platform: 'avibe',
      scope_kind: 'session',
      is_workbench: true,
    },
  },
  {
    id: 'dreq_qa_alarm',
    operation: 'alarm.create',
    kind: 'alarm',
    title: 'QA Morning Alarm',
    fire_at: '2026-12-07T00:17:00Z',
    time_zone: 'Asia/Shanghai',
    device_id: 'dev_other_iphone',
    device_name: 'iPhone',
    state: 'waiting_for_device',
    created_at: '2026-12-07T00:10:00Z',
    expires_at: '2099-12-07T04:35:00Z',
    session: {
      id: 'ses_qa_standup',
      title: 'QA Standup Sync',
      label: 'QA Standup Sync',
      platform: 'avibe',
      scope_kind: 'session',
      is_workbench: true,
    },
  },
];

const narrowEnFixtures = vaultFixtures(
  {
    ...agentsApi,
    ...vaultApi({
      grants: [],
      requests: [
        {
          ...provisionRequest,
          id: 'vrq_qa_key',
          secret_name: 'QA_SYNTHETIC_API_KEY',
          session: { id: 'ses_qa_api', title: 'QA Vault Setup', label: 'QA Vault Setup', platform: 'avibe', scope_kind: 'session', is_workbench: true },
        },
      ],
    }),
    '/api/devices/requests/pending': {
      requests: narrowEnDeviceRequests,
      current_device_id: null,
    },
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/session': { remote: true, authenticated: true, email: 'cyh@example.com' },
  },
  {
    ...teamFixtures,
    inboxSessions: [],
    unreadBySession: {},
    copy: copyFor(en),
    storage: {
      [VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox]: JSON.stringify({ state: 'open' }),
    },
  },
);

const designFrames = frames([
  {
    name: 'mobile',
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
    name: 'mobile-390-en',
    title: 'Inbox · 390px narrow phone (pending requests + toolbar + empty state)',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/inbox',
    fixtures: narrowEnFixtures,
    render: () => (
      <PhoneScreen tabBar={<ShippedTabBar inboxBadge={3} />}>
        <InboxPage onOpenSearch={() => {}} />
      </PhoneScreen>
    ),
  },
]);

export default designFrames;
