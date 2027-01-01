// Avibe's own approval card before the secure window when a Protected key signs content or a bare digest
// (approved with vault-sandbox design/sign-any.html, 2027-01-01; rendered with the real VaultApprovalCard).
// Synthetic values only: published test keys, invented names.
import { VaultApprovalCard } from '@/components/ui/vault-approval-card';
import type { VaultRequest } from '@/context/ApiContext';

import { frames } from '../../frame';
import { secret, signRequest, syntheticAddresses, vaultApi, vaultFixtures } from './fixtures';

const digest = '9c2e4b7a1f30d58e6a4b2c1d0e9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f';
const contentHex = '61766962653a70726f6772616d2d6c617965723a6b6579733a76310a'.padEnd(380, '61');

const keyListRequest: VaultRequest = {
  ...signRequest,
  id: 'vrq_sign_any_content',
  secret_name: 'PROGRAM_KEYS_ROOT',
  protection: 'protected',
  session: {
    id: 'ses_keys',
    title: '机器直接签',
    label: '机器直接签',
    platform: 'web',
    scope_kind: 'channel',
    is_workbench: true,
  },
  delivery: {
    scheme: 'ecdsa-secp256k1-der',
    digest,
    signing_context: {
      kind: 'arbitrary-content-v1',
      contentHex,
      hashAlgorithm: 'sha256',
      contentName: 'keys.json',
      digest,
    },
  },
  card: {
    ...signRequest.card,
    request_id: 'vrq_sign_any_content',
    request_type: 'sign',
    secret_name: 'PROGRAM_KEYS_ROOT',
    secret_names: ['PROGRAM_KEYS_ROOT'],
    protected_secret_names: ['PROGRAM_KEYS_ROOT'],
    protection: 'protected',
    kind: 'keypair',
    reason: '让新的程序签名钥匙生效，旧的作废。',
    command: 'sign:ecdsa-secp256k1-der',
    egress: 'signature',
    signing_addresses: syntheticAddresses,
  },
};

const digestOnlyRequest: VaultRequest = {
  ...signRequest,
  id: 'vrq_sign_any_digest',
  secret_name: 'MAIN_WALLET',
  protection: 'protected',
  session: {
    id: 'ses_gateway',
    title: '接新网关',
    label: '接新网关',
    platform: 'web',
    scope_kind: 'channel',
    is_workbench: true,
  },
  delivery: {
    scheme: 'ecdsa-secp256k1-recoverable',
    digest,
    signing_context: {
      kind: 'raw-digest-v1',
      digest,
    },
  },
  card: {
    ...signRequest.card,
    request_id: 'vrq_sign_any_digest',
    request_type: 'sign',
    secret_name: 'MAIN_WALLET',
    secret_names: ['MAIN_WALLET'],
    protected_secret_names: ['MAIN_WALLET'],
    protection: 'protected',
    kind: 'keypair',
    reason: '给网关的请求签名。',
    command: 'sign:ecdsa-secp256k1-recoverable',
    egress: 'signature',
    signing_addresses: syntheticAddresses,
  },
};

// The card reads a key's addresses from the list of entries.
const keys = vaultFixtures(vaultApi({
  secrets: ['PROGRAM_KEYS_ROOT', 'MAIN_WALLET'].map((name) => secret(name, { kind: 'keypair', protection: 'protected', signing_addresses: syntheticAddresses })),
}));

const noop = () => {};
const renderCard = (request: VaultRequest) => () => (
  <div className="p-6">
    <VaultApprovalCard request={request} onResolved={noop} onCancel={noop} />
  </div>
);

const designFrames = frames([
  { name: 'content', title: '审批 · 保护档签任意内容 · 只说多长，内容在安全窗口里看', width: 640, height: 430, status: 'approved', fixtures: keys, render: renderCard(keyListRequest) },
  { name: 'digest', title: '审批 · 保护档只有摘要 · 标准档今天的那句提醒', width: 640, height: 500, status: 'approved', fixtures: keys, render: renderCard(digestOnlyRequest) },
  { name: 'content-phone', title: '审批 · 保护档签任意内容 · 手机', width: 390, height: 480, status: 'approved', fixtures: keys, render: renderCard(keyListRequest) },
  { name: 'digest-phone', title: '审批 · 保护档只有摘要 · 手机', width: 390, height: 560, status: 'approved', fixtures: keys, render: renderCard(digestOnlyRequest) },
]);

export default designFrames;
