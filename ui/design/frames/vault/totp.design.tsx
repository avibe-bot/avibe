// Approved design frames for Vault TOTP 2FA codes (owner decision 2026-12-10).
// Draws inventory rows and row menu directly through the shipped VaultsPage using inert proposal slots.
import type { VaultSecret } from '@/context/ApiContext';
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import {
  TotpApprovalDialog,
  TotpCreateDialog,
  TotpFieldChip,
  TotpRevealProtectedSandbox,
  TotpRevealStandardDialog,
  TotpRowMenuItem,
} from '../../kit/vault-totp';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures } from './fixtures';

const githubLogin = secret('GITHUB_LOGIN', {
  description: '团队 GitHub 发布账号',
  tags: ['dev'],
  default_field: 'password',
  fields: ['username', 'password', 'totp'],
  use_count: 18,
});

const awsRootLogin = secret('AWS_ROOT_LOGIN', {
  protection: 'protected',
  description: '生产控制台主账号，每次访问需 Passkey 批准',
  tags: ['prod'],
  default_field: 'password',
  fields: ['username', 'password', 'totp'],
});

const quietFixtures = vaultFixtures(vaultApi({ grants: [], requests: [] }));
const totpListFixtures = vaultFixtures(vaultApi({ secrets: [githubLogin, awsRootLogin], grants: [], requests: [] }));
const overPhone = (dialog: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{dialog}</>);

const renderTotpChip = (item: VaultSecret, field: string) =>
  field === 'totp' ? <TotpFieldChip secretName={item.name} field={field} /> : null;

const renderTotpMenu = (item: VaultSecret) =>
  item.protection === 'standard' && item.fields?.includes('totp') ? <TotpRowMenuItem /> : null;

const designFrames = frames([
  {
    name: 'create',
    title: 'TOTP · 创建多字段登录 + 2FA（粘贴 URI / 扫二维码 + 可点击复制动态码预览）',
    width: 840,
    height: 900,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => <TotpCreateDialog />,
  },
  {
    name: 'create-phone',
    title: 'TOTP · 创建多字段登录 + 2FA · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(<TotpCreateDialog />),
  },
  {
    name: 'list-menu',
    title: 'TOTP · 保险库列表标识（「totp ›」直达入口 + 行菜单「查看 2FA 验证码」）',
    width: 1192,
    height: 640,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: totpListFixtures,
    click: ['li:has-text("GITHUB_LOGIN") >> role=button[name="{t:vaults.rowActions}"]'],
    render: consolePage(<VaultsPage renderFieldChip={renderTotpChip} extraMenuItems={renderTotpMenu} />),
  },
  {
    name: 'reveal-standard',
    title: 'TOTP · 标准档查看 2FA 验证码（每 30 秒自动更新，Seed 不出 avault）',
    width: 820,
    height: 400,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => <TotpRevealStandardDialog />,
  },
  {
    name: 'reveal-standard-phone',
    title: 'TOTP · 标准档查看 2FA 验证码 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(<TotpRevealStandardDialog />),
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
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => <TotpApprovalDialog protection="protected" />,
  },
  {
    name: 'approval-phone',
    title: 'TOTP · Agent 请求一次性 2FA 动态码审批卡片 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(<TotpApprovalDialog protection="protected" />),
  },
]);

export default designFrames;
