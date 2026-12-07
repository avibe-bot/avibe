// Vault temporary secrets (`vibe vault request NAME --temp [minutes]`, default 15 min, 5..1440):
// (1) the pending request row marked temporary in Inbox and on the Vaults page;
// (2) the one-time fill form (no tier chooser, one auto-delete line);
// (3) the filled temporary secret counting down in the Vault list alongside ordinary secrets;
// (4) the temporary secret's row menu (delete now only).
//
// Design-only frames: `InboxPage` and `VaultsPage` are the shipped components; `TempVaultPreview` and
// `TempSecretDialog` in `kit/vault-temporary.tsx` mock only the unshipped temporary-secret affordances.
import type { VaultRequest, VaultSecret } from '@/context/ApiContext';
import { InboxPage } from '@/components/workbench/InboxPage';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import { VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS } from '@/lib/vaultPendingRequests';

import { frames } from '../../frame';
import { TempSecretDialog, TempVaultPreview } from '../../kit/vault-temporary';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { inboxRow } from '../../shell/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { accessRequest, provisionRequest, secret, vaultApi, vaultFixtures, vaultSecrets } from './fixtures';

const TEMP_NAME = 'STAGING_TOKEN';
const TEMP_MINUTES = 15;
const TEMP_COUNTDOWN = '14:32';
const secondsAgo = (seconds: number) => new Date(DESIGN_NOW - seconds * 1000).toISOString();

const tempRequest: VaultRequest = {
  ...provisionRequest,
  id: 'vrq_temp_provision',
  secret_name: TEMP_NAME,
  card: {
    request_type: 'provision',
    secret_name: TEMP_NAME,
    kind: 'static',
    default_protection: 'standard',
    spec: {
      description: '预发环境一次性发布令牌',
      tags: ['deploy'],
      policy: { allowed_hosts: ['staging.api.example.com'] },
    },
  },
  session: {
    id: 'ses_staging_release',
    title: '预发环境冒烟验证',
    label: null,
    platform: 'avibe',
    scope_kind: 'project',
    is_workbench: true,
  },
};

const protectedAccess: VaultRequest = {
  ...accessRequest,
  id: 'vrq_promote_stripe',
  secret_name: 'STRIPE_LIVE_KEY',
  card: {
    ...(accessRequest.card as Record<string, unknown>),
    secret_name: 'STRIPE_LIVE_KEY',
    protection: 'protected',
    command: null,
    egress: 'api.stripe.com',
    source_selector: { env: ['STRIPE_LIVE_KEY'] },
  },
  session: {
    id: 'ses_promote',
    title: '发布收款服务到生产',
    label: null,
    platform: 'avibe',
    scope_kind: 'project',
    is_workbench: true,
  },
};

const pendingRequests = [tempRequest, provisionRequest, protectedAccess];

const tempSecret: VaultSecret = secret(TEMP_NAME, {
  description: '预发环境一次性发布令牌',
  tags: ['deploy'],
  policy: { allowed_hosts: ['staging.api.example.com'] },
  // Filled 28 seconds ago: sorts first under the default `recent` order with 14:32 left.
  created_at: secondsAgo(28),
  updated_at: secondsAgo(28),
  last_used_at: null,
  use_count: 0,
});

const inboxRows = [
  inboxRow('ses_staging_release', 'avibe', '预发环境冒烟验证', '需要临时令牌 STAGING_TOKEN 跑一次冒烟验证，15 分钟后自动删除。', 1, 1),
  inboxRow('ses_cso', null, '首席安全官', 'avault 依赖里发现 2 个高危漏洞，**升级到 0.7.0** 可以修复，要我开 PR 吗？', 6, 2),
  inboxRow('ses_demo_pr', 'avibe', 'PR #3073 交付', 'CI 失败：`unit-tests (2/8)`，是 flaky 的 SQLite 锁超时，已经重跑。', 40),
];

const openInboxStorage = {
  [VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox]: JSON.stringify({ state: 'open' }),
};

const inboxRequestFixtures = vaultFixtures(
  {
    ...vaultApi({ grants: [], requests: pendingRequests }),
    '/api/config': { ...settingsConfig, language: undefined },
  },
  {
    inboxSessions: inboxRows,
    unreadBySession: { ses_staging_release: 1, ses_cso: 2 },
    storage: openInboxStorage,
  },
);

const vaultRequestFixtures = vaultFixtures({
  ...vaultApi({ requests: pendingRequests }),
  '/api/config': { ...settingsConfig, language: undefined },
});

const tempFormFixtures = vaultFixtures(
  {
    ...vaultApi({ requests: pendingRequests }),
    '/api/config': { ...settingsConfig, language: undefined },
  },
  {
    copy: {
      'vaults.request.title': {
        zh: 'Agent 需要一个临时密钥',
        en: 'An agent needs a temporary secret',
      },
    },
  },
);

const vaultListFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [tempSecret, ...vaultSecrets],
    requests: [],
  }),
  '/api/config': { ...settingsConfig, language: undefined },
});

const inboxWithTempRequest = (
  <TempVaultPreview tempRequestName={TEMP_NAME} tempRequestMinutes={TEMP_MINUTES}>
    <InboxPage onOpenSearch={() => {}} />
  </TempVaultPreview>
);

const vaultsWithTempRequest = (
  <TempVaultPreview tempRequestName={TEMP_NAME} tempRequestMinutes={TEMP_MINUTES}>
    <VaultsPage />
  </TempVaultPreview>
);

const vaultsWithTempSecret = (
  <TempVaultPreview tempSecretName={TEMP_NAME} tempSecretCountdown={TEMP_COUNTDOWN}>
    <VaultsPage />
  </TempVaultPreview>
);

const tempFormDialog = <TempSecretDialog request={tempRequest} minutes={TEMP_MINUTES} />;

const openTempMenu = [`li:has-text("${TEMP_NAME}") >> role=button[name="{t:vaults.rowActions}"]`];

const designFrames = frames([
  {
    name: 'request-inbox',
    title: '临时密钥 · 收件箱待处理请求（与普通填写请求、保护档请求并列）',
    width: 1440,
    height: 980,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/inbox',
    fixtures: inboxRequestFixtures,
    render: () => <DesktopScreen page={inboxWithTempRequest} />,
  },
  {
    name: 'request-inbox-phone',
    title: '临时密钥 · 收件箱待处理请求 · 手机',
    width: 390,
    height: 844,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/inbox',
    fixtures: inboxRequestFixtures,
    render: phoneShell('/inbox', inboxWithTempRequest),
  },
  {
    name: 'request-vault',
    title: '临时密钥 · 保险库待处理请求',
    width: 1192,
    height: 1160,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: vaultRequestFixtures,
    render: consolePage(vaultsWithTempRequest),
  },
  {
    name: 'request-vault-phone',
    title: '临时密钥 · 保险库待处理请求 · 手机',
    width: 390,
    height: 844,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: vaultRequestFixtures,
    render: phoneShell('/vaults', vaultsWithTempRequest),
  },
  {
    name: 'form',
    title: '临时密钥 · 填写表单（无档位选择，带「填写后 15 分钟自动删除」）',
    width: 1192,
    height: 920,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: tempFormFixtures,
    render: consolePage(<><VaultsPage />{tempFormDialog}</>),
  },
  {
    name: 'form-phone',
    title: '临时密钥 · 填写表单 · 手机',
    width: 390,
    height: 940,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: tempFormFixtures,
    render: phoneShell('/vaults', <><VaultsPage />{tempFormDialog}</>),
  },
  {
    name: 'list',
    title: '临时密钥 · 保险库列表（倒计时样式与活跃授权一致，无档位标签）',
    width: 1192,
    height: 1020,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: vaultListFixtures,
    render: consolePage(vaultsWithTempSecret),
  },
  {
    name: 'list-phone',
    title: '临时密钥 · 保险库列表 · 手机',
    width: 390,
    height: 844,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: vaultListFixtures,
    render: phoneShell('/vaults', vaultsWithTempSecret),
  },
  {
    name: 'row-menu',
    title: '临时密钥 · 行菜单（仅「立即删除」）',
    width: 1192,
    height: 900,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: vaultListFixtures,
    click: openTempMenu,
    render: consolePage(vaultsWithTempSecret),
  },
  {
    name: 'row-menu-phone',
    title: '临时密钥 · 行菜单 · 手机',
    width: 390,
    height: 844,
    status: 'proposed',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: vaultListFixtures,
    click: openTempMenu,
    render: phoneShell('/vaults', vaultsWithTempSecret),
  },
]);

export default designFrames;
