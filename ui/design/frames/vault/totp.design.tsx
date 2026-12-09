// Proposed design frames for Vault TOTP 2FA codes (Step 2 of the Vault import + TOTP roadmap).
// Covers creation (Base32 / otpauth:// / QR + live preview), inventory chip & row menu,
// Standard on-demand code view, Protected sandbox live view, and Agent `vibe vault totp` approval.
import { Clock, KeyRound } from 'lucide-react';

import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import {
  TotpApprovalDialogBody,
  TotpCreateForm,
  TotpDialogFrame,
  TotpInventoryWithMenu,
  TotpRevealProtectedSandbox,
  TotpRevealStandardBody,
} from '../../kit/vault-totp';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { vaultApi, vaultFixtures } from './fixtures';

const quietFixtures = vaultFixtures(vaultApi({ grants: [], requests: [] }));
const overPhone = (dialog: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{dialog}</>);

const designFrames = frames([
  {
    name: 'create',
    title: 'TOTP · 创建多字段登录 + 2FA（粘贴 URI / 扫二维码 + 实时动态码预览）',
    width: 840,
    height: 820,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => (
      <TotpDialogFrame
        icon={KeyRound}
        title="添加密钥"
        subtitle="敏感值仅在本地加密保存，Agent 只能按名称或动态码受控调用。"
        wide
      >
        <TotpCreateForm />
      </TotpDialogFrame>
    ),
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
    render: overPhone(
      <TotpDialogFrame
        icon={KeyRound}
        title="添加密钥"
        subtitle="敏感值仅在本地加密保存，Agent 只能按名称或动态码受控调用。"
        wide
      >
        <TotpCreateForm />
      </TotpDialogFrame>,
    ),
  },
  {
    name: 'list-menu',
    title: 'TOTP · 保险库列表标识与行菜单（「查看 2FA 验证码」）',
    width: 1120,
    height: 360,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: consolePage(<TotpInventoryWithMenu />),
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
    render: () => (
      <TotpDialogFrame
        icon={Clock}
        title="2FA 动态验证码"
        subtitle="由本地 avault 实时计算，关闭弹窗后停止。"
      >
        <TotpRevealStandardBody />
      </TotpDialogFrame>
    ),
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
    render: overPhone(
      <TotpDialogFrame
        icon={Clock}
        title="2FA 动态验证码"
        subtitle="由本地 avault 实时计算，关闭弹窗后停止。"
      >
        <TotpRevealStandardBody />
      </TotpDialogFrame>,
    ),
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
      <div className="flex min-h-[560px] items-center justify-center bg-background p-6">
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
    render: () => (
      <TotpDialogFrame
        icon={Clock}
        title="Agent 请求 2FA 验证码"
        subtitle="仅签发当前 30 秒一次性动态码，不会暴露原始 2FA 密钥。"
        wide
      >
        <TotpApprovalDialogBody protection="protected" />
      </TotpDialogFrame>
    ),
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
    render: overPhone(
      <TotpDialogFrame
        icon={Clock}
        title="Agent 请求 2FA 验证码"
        subtitle="仅签发当前 30 秒一次性动态码，不会暴露原始 2FA 密钥。"
        wide
      >
        <TotpApprovalDialogBody protection="protected" />
      </TotpDialogFrame>,
    ),
  },
]);

export default designFrames;
