// Design frames for one-way Standard -> Protected Vault conversion (owner request 2026-12-14).
// Covers all required states in zh, phone (390x844) & desktop (1280x820), light theme:
//   1. Where 「改为保护档」 lives on a Standard secret (`menu-phone`, `menu-desktop`)
//   2. Confirmation dialog with finalized two-sentence disclosure (`confirm-phone`, `confirm-desktop`)
//   3. Top-level `sandbox.avibe.bot` Passkey card showing only signed facts (`sandbox-card-phone`, `sandbox-card-desktop`)
//   4. After-state showing Protected badge, preserved name/tags/skill tags, and confirmation (`after-phone`, `after-desktop`)
//   5. Refused cases: signing key & temporary secret (`refused-signing-*`, `refused-temp-*`)
//   6. Automatic background WAL cleanup end-state dialog & Protected row pending/cleared (`wal-cleanup-*`)
import { CheckCircle2 } from 'lucide-react';

import { VaultStandardUpgradeDialog } from '@/components/ui/vault-standard-upgrade-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import { VaultStandardUpgradeSandboxCard } from '../../kit/VaultStandardUpgradeSandboxCard';
import { DESIGN_NOW } from '../../shell/clock';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, syntheticAddresses, vaultApi, vaultFixtures } from './fixtures';

const noop = () => {};
const inSeconds = (seconds: number) => new Date(DESIGN_NOW + seconds * 1000).toISOString();

const awsDeployStandard = secret('AWS_DEPLOY', {
  protection: 'standard',
  description: '部署到 ap-east-1 的 IAM 用户',
  tags: ['skill:deploy-aws', 'prod'],
  default_field: 'access_key_id',
  fields: ['access_key_id', 'secret_access_key'],
  use_count: 31,
  last_used_at: '2026-12-14T06:00:00Z',
});

const awsDeployProtected = secret('AWS_DEPLOY', {
  protection: 'protected',
  description: '部署到 ap-east-1 的 IAM 用户',
  tags: ['skill:deploy-aws', 'prod'],
  default_field: 'access_key_id',
  fields: ['access_key_id', 'secret_access_key'],
  use_count: 31,
  last_used_at: '2026-12-14T06:00:00Z',
});

const awsDeployProtectedWalPending = secret('AWS_DEPLOY', {
  protection: 'protected',
  description: '部署到 ap-east-1 的 IAM 用户',
  tags: ['skill:deploy-aws', 'prod'],
  default_field: 'access_key_id',
  fields: ['access_key_id', 'secret_access_key'],
  use_count: 31,
  last_used_at: '2026-12-14T06:00:00Z',
  wal_cleanup_pending: true,
});

const githubLoginWithTotp = secret('GITHUB_DEPLOY_AUTH', {
  protection: 'standard',
  description: '发布账号密码与 2FA',
  tags: ['skill:pr-review', 'prod'],
  default_field: 'password',
  fields: ['password', 'totp'],
  field_types: { totp: 'totp' },
  use_count: 8,
  last_used_at: '2026-12-14T08:30:00Z',
});

const mpcTreasuryKey = secret('MPC_TREASURY_KEY', {
  kind: 'keypair',
  protection: 'standard',
  signer_kind: 'mpc',
  description: '托管多签密钥（外部签名器，不可改为本机保护档）',
  tags: ['crypto'],
  signing_addresses: syntheticAddresses,
  bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'],
  use_count: 3,
});

const stagingTempToken = secret('STAGING_TOKEN', {
  protection: 'standard',
  description: '预发环境一次性发布令牌',
  temporary: true,
  expires_at: inSeconds(14 * 60 + 32),
  use_count: 1,
});

const beforeFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [awsDeployStandard, githubLoginWithTotp, mpcTreasuryKey, stagingTempToken],
    grants: [],
    requests: [],
    capabilities: { totp_standard: true, totp_protected: true },
  }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
});

const afterFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [awsDeployProtected, githubLoginWithTotp, mpcTreasuryKey, stagingTempToken],
    grants: [],
    requests: [],
    capabilities: { totp_standard: true, totp_protected: true },
  }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
});

const walCleanupPendingFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [awsDeployProtectedWalPending, githubLoginWithTotp, mpcTreasuryKey, stagingTempToken],
    grants: [],
    requests: [],
    capabilities: { totp_standard: true, totp_protected: true },
  }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
});

const afterToast = (
  <div
    role="status"
    className="pointer-events-none fixed bottom-24 left-1/2 z-50 flex max-w-[calc(100vw-2rem)] -translate-x-1/2 items-center gap-2 whitespace-nowrap rounded-xl border border-mint/40 bg-surface px-4 py-2.5 text-sm font-medium text-foreground shadow-elevation-2 md:bottom-5"
  >
    <CheckCircle2 className="size-4 shrink-0 text-mint-ink" />
    <span>AWS_DEPLOY 已改为保护档</span>
  </div>
);

const overPhone = (overlay: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{overlay}</>);
const overDesktop = (overlay: React.ReactNode) => consolePage(<><VaultsPage />{overlay}</>);

const confirmDialog = (
  <VaultStandardUpgradeDialog
    open
    secretName="AWS_DEPLOY"
    description="部署到 ap-east-1 的 IAM 用户"
    fieldCount={2}
    tags={['skill:deploy-aws', 'prod']}
    onConfirm={noop}
    onClose={noop}
  />
);

const walCleanupDialog = (
  <VaultStandardUpgradeDialog
    open
    secretName="AWS_DEPLOY"
    description="部署到 ap-east-1 的 IAM 用户"
    fieldCount={2}
    tags={['skill:deploy-aws', 'prod']}
    walCleanupPending
    onConfirm={noop}
    onClose={noop}
  />
);

const designFrames = frames([
  // 1. Entry point on a Standard secret
  {
    name: 'menu-phone',
    title: '标准档改为保护档 · 列表行「…」菜单入口 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=0'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'menu-desktop',
    title: '标准档改为保护档 · 列表行「…」菜单入口 · 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=0'],
    render: consolePage(<VaultsPage />),
  },
  // 2. Avibe confirmation dialog (finalized 2-sentence disclosure + running-command clause)
  {
    name: 'confirm-phone',
    title: '标准档改为保护档 · 确认弹窗 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    render: overPhone(confirmDialog),
  },
  {
    name: 'confirm-desktop',
    title: '标准档改为保护档 · 确认弹窗 · 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    render: overDesktop(confirmDialog),
  },
  // 3. Top-level sandbox.avibe.bot Passkey card (signed facts only: action, name, field count)
  {
    name: 'sandbox-card-phone',
    title: '标准档改为保护档 · sandbox.avibe.bot 通行密钥确认卡 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    render: () => <VaultStandardUpgradeSandboxCard secretName="AWS_DEPLOY" fieldCount={2} compact />,
  },
  {
    name: 'sandbox-card-desktop',
    title: '标准档改为保护档 · sandbox.avibe.bot 通行密钥确认卡 · 桌面',
    width: 1280,
    height: 820,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    render: () => <VaultStandardUpgradeSandboxCard secretName="AWS_DEPLOY" fieldCount={2} />,
  },
  // 4. After-state (Protected badge + preserved tags/skill tags + toast)
  {
    name: 'after-phone',
    title: '标准档改为保护档 · 完成态（已切换保护档）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: afterFixtures,
    render: overPhone(afterToast),
  },
  {
    name: 'after-desktop',
    title: '标准档改为保护档 · 完成态（已切换保护档）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: afterFixtures,
    render: overDesktop(afterToast),
  },
  // 5a. Refused case: external/MPC signing key (local keys & HD wallets are now convertible; see vault/standard-upgrade-keys/*)
  {
    name: 'refused-signing-phone',
    title: '标准档改为保护档 · 拒绝态（外部/MPC 签名密钥）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=2'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'refused-signing-desktop',
    title: '标准档改为保护档 · 拒绝态（外部/MPC 签名密钥）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=2'],
    render: consolePage(<VaultsPage />),
  },
  // 5b. Refused case: temporary secret
  {
    name: 'refused-temp-phone',
    title: '标准档改为保护档 · 拒绝态（临时密钥）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=3'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'refused-temp-desktop',
    title: '标准档改为保护档 · 拒绝态（临时密钥）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: beforeFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=3'],
    render: consolePage(<VaultsPage />),
  },
  // 6a. Dialog end state while background WAL cleanup is owed (desktop first, then phone)
  {
    name: 'wal-cleanup-dialog-desktop',
    title: '标准档改为保护档 · 完成弹窗（旧密文后台清除中）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walCleanupPendingFixtures,
    render: overDesktop(walCleanupDialog),
  },
  {
    name: 'wal-cleanup-dialog-phone',
    title: '标准档改为保护档 · 完成弹窗（旧密文后台清除中）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walCleanupPendingFixtures,
    render: overPhone(walCleanupDialog),
  },
  // 6b. Protected row while background WAL cleanup is owed (desktop first, then phone)
  {
    name: 'wal-cleanup-row-pending-desktop',
    title: '标准档改为保护档 · 保护档列表行（旧标准档密文清除中）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walCleanupPendingFixtures,
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'wal-cleanup-row-pending-phone',
    title: '标准档改为保护档 · 保护档列表行（旧标准档密文清除中）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walCleanupPendingFixtures,
    render: phoneShell('/vaults', <VaultsPage />),
  },
  // 6c. Protected row after background WAL cleanup clears (line gone, nothing shown after)
  {
    name: 'wal-cleanup-row-cleared-desktop',
    title: '标准档改为保护档 · 保护档列表行（后台清除完毕，状态行消失）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: afterFixtures,
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'wal-cleanup-row-cleared-phone',
    title: '标准档改为保护档 · 保护档列表行（后台清除完毕，状态行消失）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: afterFixtures,
    render: phoneShell('/vaults', <VaultsPage />),
  },
]);

export default designFrames;
