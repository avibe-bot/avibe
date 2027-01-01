// Avibe's own card before the secure window when a Protected key signs content that is no transaction or
// typed order (kit/vault-sign-content.tsx). The window itself: vault-sandbox design/sign-any.html.
// Synthetic values: published test keys, invented names.
import type { VaultRequestSessionDisplay } from '@/components/ui/vault-request-session';

import { frames } from '../../frame';
import { VaultSignContentCard } from '../../kit/vault-sign-content';
import { vaultFixtures } from './fixtures';

const session = (id: string, label: string): VaultRequestSessionDisplay => ({ id, label, isWorkbench: true, isIdFallback: false });
const eth = '0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf';
const digest = '9c2e4b7a1f30d58e6a4b2c1d0e9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f';

const keyList = () => (
  <div className="p-6">
    <VaultSignContentCard
      name="PROGRAM_KEYS_ROOT" session={session('ses_keys', '机器直接签')} reason="让新的程序签名钥匙生效，旧的作废。"
      scheme="ecdsa-secp256k1-der" addresses={{}} signs={{ kind: 'content', bytes: 190 }}
    />
  </div>
);
const digestOnly = () => (
  <div className="p-6">
    <VaultSignContentCard
      name="MAIN_WALLET" session={session('ses_gateway', '接新网关')} reason="给网关的请求签名。"
      scheme="ecdsa-secp256k1-recoverable" addresses={{ eth }} signs={{ kind: 'digest', digest }}
    />
  </div>
);

const designFrames = frames([
  { name: 'content', title: '审批 · 保护档签任意内容 · 只说多长，内容在安全窗口里看', width: 640, height: 430, status: 'approved', fixtures: vaultFixtures(), render: keyList },
  { name: 'digest', title: '审批 · 保护档只有摘要 · 标准档今天的那句提醒', width: 640, height: 500, status: 'approved', fixtures: vaultFixtures(), render: digestOnly },
  { name: 'content-phone', title: '审批 · 保护档签任意内容 · 手机', width: 390, height: 480, status: 'approved', fixtures: vaultFixtures(), render: keyList },
  { name: 'digest-phone', title: '审批 · 保护档只有摘要 · 手机', width: 390, height: 560, status: 'approved', fixtures: vaultFixtures(), render: digestOnly },
]);

export default designFrames;
