// Shipped design frames for connecting 1Password vaults to Avibe's Vault
// (ui/design: vault/onepassword/*; owner approved 2027-01-02).
// Renders ONLY shipped product components (`VaultsPage`, `VaultOnePasswordConnectView`,
// `VaultOnePasswordEntryView`, `VaultOnePasswordDisconnectView`) with synthetic fixtures.
// No real token and no secret value exists anywhere in this file.
import type { ReactNode } from 'react';

import { VaultApprovalDialog } from '@/components/ui/vault-approval-dialog';
import {
  VaultOnePasswordConnectView,
  VaultOnePasswordSourceChoice,
} from '@/components/ui/vault-onepassword-connect';
import { VaultOnePasswordDisconnectView } from '@/components/ui/vault-onepassword-disconnect-dialog';
import { VaultOnePasswordEntryView } from '@/components/ui/vault-onepassword-entry-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import type { VaultRequest, VaultSecret, VaultSourceSummary } from '@/context/ApiContext';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures, vaultSecrets } from './fixtures';

const noop = () => {};
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const inSeconds = (seconds: number) => new Date(DESIGN_NOW + seconds * 1000).toISOString();

const SOURCE_ID = '00112233445566778899aabbccddeeff';
const VAULT_AVIBE_ID = 'avibevault0000000000000001';
const VAULT_WORK_ID = 'workvault00000000000000002';
const VAULT = 'Avibe';
const WORK = '工作';

function opSecret(
  name: string,
  vaultId: string,
  vaultTitle: string,
  itemId: string,
  title: string,
  extra: Partial<VaultSecret> = {},
): VaultSecret {
  return secret(name, {
    source: 'op-reference',
    default_field: null,
    fields: [],
    onepassword: {
      source_id: SOURCE_ID,
      vault_id: vaultId,
      vault_title: vaultTitle,
      item_id: itemId,
      title,
      category: 'Login',
      fields_known: false,
    },
    ...extra,
  });
}

const githubOpen: VaultSecret = opSecret('GITHUB_WORK', VAULT_AVIBE_ID, VAULT, 'item0000000000000000000001', 'GitHub（工作）', {
  default_field: 'password',
  fields: ['username', 'password', 'totp'],
  field_types: { totp: 'totp' },
  onepassword: {
    source_id: SOURCE_ID,
    vault_id: VAULT_AVIBE_ID,
    vault_title: VAULT,
    item_id: 'item0000000000000000000001',
    title: 'GitHub（工作）',
    category: 'Login',
    fields_known: true,
  },
  policy: { allowed_hosts: ['github.com'] },
  use_count: 3,
  last_used_at: ago(120),
  tags: ['work'],
});

const avibeEntries: VaultSecret[] = [
  opSecret('GITHUB_WORK', VAULT_AVIBE_ID, VAULT, 'item0000000000000000000001', 'GitHub（工作）', {
    policy: { allowed_hosts: ['github.com'] },
    use_count: 3,
    last_used_at: ago(120),
    tags: ['work'],
  }),
  opSecret('CLOUDFLARE', VAULT_AVIBE_ID, VAULT, 'item0000000000000000000002', 'Cloudflare', {
    policy: { allowed_hosts: ['dash.cloudflare.com'] },
    use_count: 1,
    last_used_at: ago(60 * 24),
  }),
  opSecret('STRIPE_API', VAULT_AVIBE_ID, VAULT, 'item0000000000000000000003', 'Stripe API', {
    policy: { allowed_hosts: ['api.stripe.com'] },
    use_count: 12,
    last_used_at: ago(60 * 24 * 3),
  }),
  opSecret('ALIYUN', VAULT_AVIBE_ID, VAULT, 'item0000000000000000000004', '阿里云 主账号', {
    policy: { allowed_hosts: ['signin.aliyun.com'] },
  }),
];

const workEntries: VaultSecret[] = [
  opSecret('DEPLOY_BASTION', VAULT_WORK_ID, WORK, 'item0000000000000000000005', 'deploy@bastion'),
  opSecret('PROD_DB', VAULT_WORK_ID, WORK, 'item0000000000000000000006', 'Production DB'),
];

const VAULTS_SUMMARY = [
  { id: VAULT_AVIBE_ID, name: VAULT, count: avibeEntries.length },
  { id: VAULT_WORK_ID, name: WORK, count: workEntries.length },
];

const OP_CAPS = { onepassword: true, onepassword_manage: true };

const opApprovalRequest: VaultRequest = {
  id: 'vrq_op_taobao',
  request_type: 'access',
  secret_name: 'TAOBAO_COM',
  requester: {},
  delivery: {},
  status: 'pending',
  message_id: null,
  created_at: ago(2),
  decided_at: null,
  expires_at: inSeconds(15 * 60),
  session: {
    id: 'ses_orders',
    title: '查询本月订单',
    label: null,
    platform: 'avibe',
    scope_kind: 'project',
    is_workbench: true,
  },
  card: {
    request_type: 'access',
    secret_name: 'TAOBAO_COM',
    kind: 'static',
    protection: 'standard',
    command: 'python scripts/fetch_orders.py --month 2027-01',
    egress: 'taobao.com',
    source_selector: { env: ['TAOBAO_COM'] },
    grant_options: [
      {
        grant_id: 'grt_op_taobao',
        default_ttl_seconds: 300,
        session_binding_default: true,
        member_count: 1,
        member_snapshot: ['TAOBAO_COM'],
        member_fields: [
          {
            name: 'TAOBAO_COM',
            default_field: 'password',
            fields: ['username', 'password'],
            onepassword: {
              source_id: SOURCE_ID,
              vault_id: VAULT_AVIBE_ID,
              vault_title: VAULT,
              item_id: 'item0000000000000000000009',
              title: '淘宝',
              category: 'Login',
              fields_known: true,
            },
          },
        ],
      },
    ],
  },
};

const approvalFixtures = vaultFixtures(
  vaultApi({
    secrets: [...vaultSecrets.slice(0, 3), ...avibeEntries, ...workEntries],
    grants: [],
    requests: [opApprovalRequest],
    capabilities: OP_CAPS,
    sources: makeSources(),
  }),
);

const approvalPhoneFixtures = vaultFixtures(
  vaultApi({
    secrets: [...vaultSecrets.slice(0, 1), ...avibeEntries, ...workEntries],
    grants: [],
    requests: [opApprovalRequest],
    capabilities: OP_CAPS,
    sources: makeSources(),
  }),
);

const approvalDialog = (
  <VaultApprovalDialog request={opApprovalRequest} onResolved={noop} onClose={noop} />
);

// 40 Chinese characters: verifies long vault names wrap cleanly on a 390px phone approval card without cutting.
const LONG_ZH_VAULT = '亚太区华东生产环境多活集群核心支付与订单结算共享基础运维凭证统一管理专用总保险库';
const opLongVaultApprovalRequest: VaultRequest = {
  ...opApprovalRequest,
  id: 'vrq_op_long_vault',
  card: {
    ...opApprovalRequest.card,
    grant_options: [
      {
        grant_id: 'grt_op_long_vault',
        default_ttl_seconds: 300,
        session_binding_default: true,
        member_count: 1,
        member_snapshot: ['TAOBAO_COM'],
        member_fields: [
          {
            name: 'TAOBAO_COM',
            default_field: 'password',
            fields: ['username', 'password'],
            onepassword: {
              source_id: SOURCE_ID,
              vault_id: VAULT_AVIBE_ID,
              vault_title: LONG_ZH_VAULT,
              item_id: 'item0000000000000000000009',
              title: '淘宝',
              category: 'Login',
              fields_known: true,
            },
          },
        ],
      },
    ],
  },
};

const longVaultApprovalDialog = (
  <VaultApprovalDialog request={opLongVaultApprovalRequest} onResolved={noop} onClose={noop} />
);

function makeSources(
  lastCode: string | null = null,
  extra: Partial<VaultSourceSummary> = {},
  workState: 'active' | 'gone' = 'active',
): VaultSourceSummary[] {
  return [
    {
      source_id: SOURCE_ID,
      last_look: Math.floor(DESIGN_NOW / 1000) - 60,
      last_code: lastCode,
      ...extra,
      vaults: [
        {
          id: VAULT_AVIBE_ID,
          title: VAULT,
          state: 'active',
          content_version: 1,
          active_items: avibeEntries.length,
        },
        {
          id: VAULT_WORK_ID,
          title: WORK,
          state: workState,
          content_version: workState === 'gone' ? null : 1,
          active_items: workState === 'gone' ? 0 : workEntries.length,
        },
      ],
    },
  ];
}

const emptyFixtures = vaultFixtures(
  vaultApi({ secrets: [], grants: [], requests: [], capabilities: OP_CAPS, sources: [] }),
);

const desktopFixtures = (
  lastCode: string | null = null,
  extra: Partial<VaultSourceSummary> = {},
  workState: 'active' | 'gone' = 'active',
) =>
  vaultFixtures(
    vaultApi({
      secrets: [
        ...vaultSecrets.slice(0, 3),
        ...avibeEntries,
        ...(workState === 'gone' ? [] : workEntries),
      ],
      grants: [],
      requests: [],
      capabilities: OP_CAPS,
      sources: makeSources(lastCode, extra, workState),
    }),
  );

const phoneFixtures = (
  lastCode: string | null = null,
  extra: Partial<VaultSourceSummary> = {},
) =>
  vaultFixtures(
    vaultApi({
      secrets: [...vaultSecrets.slice(0, 1), ...avibeEntries, ...workEntries],
      grants: [],
      requests: [],
      capabilities: OP_CAPS,
      sources: makeSources(lastCode, extra),
    }),
  );

const sourceChoice = <VaultOnePasswordSourceChoice value="onepassword" onChange={noop} />;

const connectRefusedDialog = (
  <VaultOnePasswordConnectView
    open
    onOpenChange={noop}
    phase="paste"
    sourceChoice={sourceChoice}
    displayDots
    hasToken
    tokenRefused
  />
);

const entryOpenDialog = (
  <VaultOnePasswordEntryView
    open
    onOpenChange={noop}
    secret={githubOpen}
    vaultTitle={VAULT}
    allowHosts={['github.com']}
    onAllowHostsChange={noop}
    alwaysAsk={false}
    onAlwaysAskChange={noop}
    tags={['work']}
    onTagsChange={noop}
    canManage
  />
);

const shipped = { status: 'shipped' as const, route: '/vaults' };
const overPage = (overlay?: ReactNode) => consolePage(<><VaultsPage />{overlay}</>);
const overPhone = (overlay?: ReactNode) => phoneShell('/vaults', <><VaultsPage />{overlay}</>);

const desktop = (
  name: string,
  title: string,
  height: number,
  overlay?: ReactNode,
  fixtures = desktopFixtures(),
): FrameSpec => ({
  ...shipped,
  name,
  title,
  width: 1192,
  height,
  fixtures,
  render: overPage(overlay),
});

const phone = (
  name: string,
  title: string,
  height: number,
  overlay?: ReactNode,
  fixtures = phoneFixtures(),
): FrameSpec => ({
  ...shipped,
  name,
  title,
  width: 390,
  height,
  fixtures,
  render: overPhone(overlay),
});

// 16h13m after DESIGN_NOW (2026-11-01 16:00 UTC+8) -> 明天 08:13.
const LIMIT_RETRY_SECS = 16 * 3600 + 13 * 60;

const designFrames = frames([
  {
    ...shipped,
    name: 'empty',
    title: '入口 · 空保险库：那一句里多了「或者连接 1Password」，按钮还是那两个',
    width: 1192,
    height: 520,
    fixtures: emptyFixtures,
    render: consolePage(<VaultsPage />),
  },
  desktop(
    'connect',
    '① 连接 · 「导入」按钮里选 1Password：两步，1Password 那一页的链接，一个贴令牌的框',
    700,
    <VaultOnePasswordConnectView open onOpenChange={noop} phase="paste" sourceChoice={sourceChoice} />,
  ),
  desktop(
    'connect-refused',
    '① 连接 · 1Password 不认这串令牌：一句话',
    740,
    connectRefusedDialog,
  ),
  desktop(
    'connected',
    '① 连接 · 贴进去以后：令牌能打开的每个保险库，各有多少条',
    560,
    <VaultOnePasswordConnectView open onOpenChange={noop} phase="connected" vaults={VAULTS_SUMMARY} />,
  ),
  desktop(
    'groups',
    '② 保险库 · 我们自己的列表下面，每个保险库各成一组',
    1080,
  ),
  desktop(
    'entry-open',
    '③ 点开一条 · 1Password 的部分只读；在 Avibe 这边的和我们自己的密钥一样：允许的域名、要不要先问、标签',
    1080,
    entryOpenDialog,
  ),
  desktop(
    'not-reachable',
    '④ 1Password 连不上：这个账号的几组上面只说一句，列表留着，我们自己的照常',
    1110,
    undefined,
    desktopFixtures('unreachable'),
  ),
  desktop(
    'refused',
    '④ 1Password 不再接受这个授权：一句话和一个按钮，列表留着，什么都不删',
    1110,
    undefined,
    desktopFixtures('revoked'),
  ),
  desktop(
    'vault-gone',
    '④ 其中一个保险库 1Password 不再给了：只有那一组换成一句话，另一组照常',
    960,
    undefined,
    desktopFixtures(null, {}, 'gone'),
  ),
  desktop(
    'moved-home',
    '④ 原来的令牌在这台电脑上用不了了：一句话和同一个按钮',
    1110,
    undefined,
    desktopFixtures('cannot_open'),
  ),
  desktop(
    'replace',
    '⑤ 换令牌 · 从组的「⋯」或那一句旁的按钮进来：同一张表，标题和第一句不同',
    1080,
    <VaultOnePasswordConnectView open onOpenChange={noop} phase="paste" replace />,
  ),
  desktop(
    'replaced',
    '⑤ 换令牌 · 换好以后：提醒到 1Password 删掉旧的服务帐户',
    1080,
    <VaultOnePasswordConnectView open onOpenChange={noop} phase="connected" vaults={VAULTS_SUMMARY} replace />,
  ),
  desktop(
    'disconnect',
    '⑤ 断开 · 整把令牌一起断：说出会消失的是哪几组',
    1080,
    <VaultOnePasswordDisconnectView open onOpenChange={noop} vaults={[VAULT, WORK]} onConfirm={noop} />,
  ),
  desktop(
    'approval',
    '⑥ 审批 · 每次先问的 1Password 条目：名称旁标出标题和所属保险库',
    920,
    approvalDialog,
    approvalFixtures,
  ),
  phone(
    'connect-phone',
    '① 连接 · 手机 · 「导入」按钮里选 1Password：两步，一个贴令牌的框',
    760,
    <VaultOnePasswordConnectView open onOpenChange={noop} phase="paste" sourceChoice={sourceChoice} />,
  ),
  phone(
    'groups-phone',
    '② 保险库 · 手机 · 令牌能打开的每个保险库各成一组',
    1340,
  ),
  phone(
    'entry-open-phone',
    '③ 点开一条 · 手机',
    1340,
    entryOpenDialog,
  ),
  phone(
    'limit-reached-phone',
    '④ 手机 · 1Password 今天的次数用完了：一句话，说到几点',
    1420,
    undefined,
    phoneFixtures('limit', { retry_after_secs: LIMIT_RETRY_SECS }),
  ),
  phone(
    'approval-phone',
    '⑥ 审批 · 手机 · 每次先问的 1Password 条目：名称旁标出标题和所属保险库',
    920,
    approvalDialog,
    approvalPhoneFixtures,
  ),
  phone(
    'approval-long-vault-phone',
    '⑥ 审批 · 手机 · 40 字中文保险库名换行展示、不截断且仍在标题前',
    960,
    longVaultApprovalDialog,
    approvalPhoneFixtures,
  ),
]);

export default designFrames;
