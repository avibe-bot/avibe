// Shipped design frames for Vault TOTP 2FA codes (owner decision 2026-12-10).
// Avibe-owned frames render directly from shipped VaultsPage, VaultSecretDialog,
// VaultTotpRevealDialogView, and VaultApprovalCard. Only `reveal-protected` stays
// as an approved reference for the separate `sandbox.avibe.bot` surface until promotion.
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { VaultApprovalCard } from '@/components/ui/vault-approval-card';
import { VaultSecretDialog } from '@/components/ui/vault-secret-dialog';
import { VaultTotpRevealDialogView } from '@/components/ui/vault-totp-reveal-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import type { VaultRequest } from '@/context/ApiContext';
import { VAULT_SANDBOX_MANIFEST_PATH } from '@/lib/vaultSandboxManifest';

import { frames } from '../../frame';
import { TotpRevealProtectedSandbox } from '../../kit/vault-totp';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures } from './fixtures';

const noop = () => {};

const githubLogin = secret('GITHUB_LOGIN', {
  description: '团队 GitHub 发布账号',
  tags: ['dev'],
  default_field: 'password',
  fields: ['username', 'password', 'totp'],
  field_types: { totp: 'totp' },
  use_count: 18,
});

const awsRootLogin = secret('AWS_ROOT_LOGIN', {
  protection: 'protected',
  description: '生产控制台主账号，每次访问需 Passkey 批准',
  tags: ['prod'],
  default_field: 'password',
  fields: ['username', 'password', 'totp'],
  field_types: { totp: 'totp' },
});

const github2fa = secret('GITHUB_2FA', {
  protection: 'protected',
  description: '团队 GitHub 管理员两步验证',
  tags: ['prod'],
  field_types: { value: 'totp' },
});

const npm2fa = secret('NPM_2FA', {
  description: '发包账号 2FA 动态码',
  tags: ['dev'],
  field_types: { value: 'totp' },
});

const totpCreateRequest: VaultRequest = {
  id: 'vrq_totp_create_demo',
  request_type: 'provision',
  secret_name: 'GITHUB_LOGIN',
  status: 'pending',
  requester: null,
  delivery: {},
  card: {
    default_protection: 'standard',
    spec: {
      kind: 'static',
      protection: 'standard',
      default_field: 'password',
      fields: ['username', 'password', 'totp'],
      field_types: { totp: 'totp' },
    },
  },
  created_at: '2026-12-10T01:00:00Z',
  decided_at: null,
  message_id: null,
  expires_at: null,
};

const totpApprovalRequest: VaultRequest = {
  id: 'vrq_totp_approval_demo',
  request_type: 'access',
  secret_name: 'GITHUB_LOGIN',
  status: 'pending',
  requester: {
    session_id: 'ses_demo_totp',
    session_title: '自动登录 GitHub 配置 Webhook',
  },
  delivery: {
    field: 'totp',
    reason: '在浏览器中填写两步验证 6 位动态码',
  },
  card: {
    card_type: 'approval',
    request_id: 'vrq_totp_approval_demo',
    request_type: 'access',
    secret_name: 'GITHUB_LOGIN',
    secret_names: ['GITHUB_LOGIN'],
    protected_secret_names: ['GITHUB_LOGIN'],
    source_selector: { env: ['GITHUB_LOGIN.totp'] },
    purpose: 'totp',
    command: 'vibe vault totp GITHUB_LOGIN.totp',
    session_id: 'ses_demo_totp',
    protection: 'protected',
    kind: 'static',
    approve_once: true,
    one_shot: false,
    grant_options: [
      {
        grant_id: 'vgr_totp_demo',
        source_selector: { env: ['GITHUB_LOGIN.totp'] },
        purpose: 'totp',
        default_grant_duration: 'one-time',
        grant_duration_options: ['one-time', 300, 1800, 3600],
        default_ttl_seconds: 60,
        ttl_options_seconds: [60, 300, 1800, 3600],
        session_binding_default: true,
        member_count: 1,
        member_snapshot: ['GITHUB_LOGIN'],
      },
    ],
  },
  created_at: '2026-12-10T01:00:00Z',
  decided_at: null,
  message_id: null,
  expires_at: null,
};

const totpCapabilities = { totp_standard: true, totp_protected: true };
const quietFixtures = vaultFixtures({
  ...vaultApi({ grants: [], requests: [], capabilities: totpCapabilities }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: null },
});
const totpListFixtures = vaultFixtures(
  vaultApi({ secrets: [githubLogin, awsRootLogin], grants: [], requests: [], capabilities: totpCapabilities }),
);
const revealEnvelope = { ciphertext: 'c', nonce: 'n', wrap_meta: 'w' };
const protectedTotpListFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [awsRootLogin, github2fa, npm2fa],
    grants: [],
    requests: [],
    capabilities: totpCapabilities,
  }),
  '/api/vault/secrets/AWS_ROOT_LOGIN/reveal-context': { ok: true, context: {}, envelope: revealEnvelope },
  '/api/vault/secrets/GITHUB_2FA/reveal-context': { ok: true, context: {}, envelope: revealEnvelope },
  // Opening a Protected row menu warms the sandbox client; fixture its manifest read so shots report zero unfixtured calls.
  [VAULT_SANDBOX_MANIFEST_PATH]: {},
});
const overPhone = (dialog: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{dialog}</>);

const shippedCreateDialog = (
  <VaultSecretDialog
    open
    request={totpCreateRequest}
    onOpenChange={noop}
    onCreated={noop}
  />
);

const shippedRevealStandardDialog = (
  <VaultTotpRevealDialogView
    open
    onOpenChange={noop}
    recordLabel="GITHUB_LOGIN.totp"
    code="482910"
    remainingSeconds={23}
    period={30}
    loading={false}
    error={null}
    copied={false}
    onCopy={noop}
    onRetry={noop}
  />
);

const shippedApprovalDialog = (
  <Dialog open onOpenChange={noop}>
    <DialogContent keepOnOutsideClick className="max-w-xl">
      <DialogTitle className="sr-only">Agent requests a 2FA code</DialogTitle>
      <VaultApprovalCard
        request={totpApprovalRequest}
        onResolved={noop}
        onCancel={noop}
      />
    </DialogContent>
  </Dialog>
);

const designFrames = frames([
  {
    name: 'create',
    title: 'TOTP · 创建多字段登录 + 2FA（粘贴 URI / 扫二维码 + 可点击复制动态码预览）',
    width: 840,
    height: 900,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => shippedCreateDialog,
  },
  {
    name: 'create-phone',
    title: 'TOTP · 创建多字段登录 + 2FA · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(shippedCreateDialog),
  },
  {
    name: 'list-menu',
    title: 'TOTP · 保险库列表标识（「totp ›」直达入口 + 行菜单「查看 2FA 验证码」）',
    width: 1192,
    height: 640,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: totpListFixtures,
    click: ['li:has-text("GITHUB_LOGIN") >> role=button[name="{t:vaults.rowActions}"]'],
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'protected-row-desktop',
    title: 'TOTP · 保护档行（多字段 totp › + 单值 2FA › 标识，混合行菜单含「查看密钥」与「查看 2FA 动态码」）',
    width: 1192,
    height: 680,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: protectedTotpListFixtures,
    click: ['li:has-text("AWS_ROOT_LOGIN") >> role=button[name="{t:vaults.rowActions}"]'],
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'protected-row-single-menu-desktop',
    title: 'TOTP · 保护档单值 2FA 行菜单（仅「查看 2FA 动态码」，无冗余「查看密钥」）',
    width: 1192,
    height: 680,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: protectedTotpListFixtures,
    click: ['li:has-text("GITHUB_2FA") >> role=button[name="{t:vaults.rowActions}"]'],
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'protected-row-phone',
    title: 'TOTP · 保护档行与菜单 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: protectedTotpListFixtures,
    click: ['li:has-text("AWS_ROOT_LOGIN") >> role=button[name="{t:vaults.rowActions}"]'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'protected-row-single-menu-phone',
    title: 'TOTP · 保护档单值 2FA 行菜单 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: protectedTotpListFixtures,
    click: ['li:has-text("GITHUB_2FA") >> role=button[name="{t:vaults.rowActions}"]'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'reveal-standard',
    title: 'TOTP · 标准档查看 2FA 验证码（每 30 秒自动更新，Seed 不出 avault）',
    width: 820,
    height: 400,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => shippedRevealStandardDialog,
  },
  {
    name: 'reveal-standard-phone',
    title: 'TOTP · 标准档查看 2FA 验证码 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(shippedRevealStandardDialog),
  },
  {
    name: 'reveal-protected',
    title: 'TOTP · 保护档安全窗口（sandbox.avibe.bot 解锁后实时展示动态码）',
    width: 820,
    height: 620,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => (
      <div className="flex min-h-full items-center justify-center bg-background p-6">
        <TotpRevealProtectedSandbox />
      </div>
    ),
  },
  {
    name: 'approval',
    title: 'TOTP · Agent 请求一次性 2FA 动态码审批卡片（默认「仅这一次」）',
    width: 820,
    height: 660,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => shippedApprovalDialog,
  },
  {
    name: 'approval-phone',
    title: 'TOTP · Agent 请求一次性 2FA 动态码审批卡片 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(shippedApprovalDialog),
  },
]);

export default designFrames;
