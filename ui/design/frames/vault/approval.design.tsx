// The one approval dialog (VaultApprovalDialog around VaultApprovalCard) as the Vaults page's Review opens
// it: an agent asks to use a secret, a skill asks for its tagged set, an agent asks to sign or to delete.
// The chat cards and the floating approval bar open the same dialog.
import type { VaultRequest } from '@/context/ApiContext';
import { VaultApprovalDialog } from '@/components/ui/vault-approval-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { accessRequest, deleteRequest, signRequest, skillAccessRequest, vaultApi, vaultFixtures } from './fixtures';

const page = consolePage(<VaultsPage />);
const phone = phoneShell('/vaults', <VaultsPage />);
// The shell adopts the instance's saved language, so an `--lang en` capture needs `/api/config` to match.
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pending = (request: VaultRequest) => vaultFixtures({
  ...vaultApi({ grants: [], requests: [request] }),
  '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
});
const review = ['role=button[name="{t:vaults.requests.review}"]'];
const noop = () => {};
// Signed on the phone while the same card stood open on the desktop.
const ended = () => <VaultApprovalDialog request={signRequest} ended onResolved={noop} onClose={noop} />;

// A new Bitcoin signing request as a list carries it (protected Bitcoin contract rev0.4 §4.3, #3871):
// no card, delivery or session, but its key's name and tier, so the row reads like a Taproot one. A
// name too long for the summary is withheld and the row keeps the generic line. The row offers only
// Review; the dialog reads it in full first.
const signSummary: VaultRequest = {
  ...signRequest, id: 'vrq_btc', secret_name: 'BTC_COLD_KEY', protection: 'protected', requester: null, delivery: null, message_id: null, card: null, session: null,
};
const summaryFixtures = (full: unknown, summary: VaultRequest = signSummary) =>
  vaultFixtures({ ...vaultApi({ grants: [], requests: [summary] }), '/api/vault/requests/vrq_btc': full });

// Four review states for the approval card clarity upgrade:
// (1) reason + command, (2) command only, (3) neither (visible silence), (4) protected fetch with reason + egress.
const clarityWithReasonAndCommand: VaultRequest = {
  ...accessRequest,
  id: 'vrq_clarity_reason_cmd',
  card: {
    ...accessRequest.card,
    reason: isEn ? 'Sync daily embedding vectors to the search index' : '同步每日向量索引到检索库',
    command: 'python scripts/sync_embeddings.py --since 2026-12-01',
    egress: 'POST api.openai.com/v1/embeddings',
  },
};

const clarityCommandOnly: VaultRequest = {
  ...accessRequest,
  id: 'vrq_clarity_cmd_only',
  card: {
    ...accessRequest.card,
    reason: null,
    command: 'python scripts/sync_embeddings.py --since 2026-12-01',
    egress: null,
  },
};

const claritySilent: VaultRequest = {
  ...accessRequest,
  id: 'vrq_clarity_silent',
  delivery: {},
  card: {
    ...accessRequest.card,
    reason: null,
    command: null,
    egress: null,
  },
};

const clarityProtectedFetch: VaultRequest = {
  ...accessRequest,
  id: 'vrq_clarity_protected_fetch',
  secret_name: 'SUPABASE_OPS_WRITE_TOKEN',
  session: {
    id: 'ses_demo_cloudops',
    title: isEn ? 'Cloud ops · Supabase dev key' : '云运维 · 创建 Supabase dev 临时密钥',
    label: null,
    platform: 'web',
    scope_kind: 'channel',
    is_workbench: true,
  },
  delivery: { mode: 'fetch', host: 'api.supabase.com', method: 'POST' },
  card: {
    ...accessRequest.card,
    secret_name: 'SUPABASE_OPS_WRITE_TOKEN',
    secret_names: ['SUPABASE_OPS_WRITE_TOKEN'],
    protected_secret_names: ['SUPABASE_OPS_WRITE_TOKEN'],
    protection: 'protected',
    purpose: 'fetch',
    reason: isEn ? 'Create a temporary API key in the Supabase dev project' : '在 Supabase dev 项目里创建一个临时 API Key',
    command: null,
    egress: 'POST api.supabase.com/v1/projects/dev-proj/api-keys',
    source_selector: { env: ['SUPABASE_OPS_WRITE_TOKEN'] },
    grant_options: [{
      grant_id: 'grt_clarity_prot',
      default_ttl_seconds: 300,
      session_binding_default: true,
      member_count: 1,
      member_snapshot: ['SUPABASE_OPS_WRITE_TOKEN'],
      unlock_material: [{
        name: 'SUPABASE_OPS_WRITE_TOKEN',
        kind: 'static',
        envelope: { ciphertext: 'c2VhbGVk', nonce: 'bm9uY2U=', wrap_meta: '{}' },
      }],
    }],
  },
};

// Named fields under names as long as their owner made them: one secret, and several at once.
const warehouse = { name: 'ANALYTICS_PRODUCTION_DATABASE', default_field: 'migrate_url', fields: ['migrate_url', 'runtime_url'] };
const deployLogin = { name: 'STAGING_DEPLOY_LOGIN', default_field: 'password', fields: ['password', 'username'] };
const withFields = (id: string, members: Array<typeof warehouse>): VaultRequest => {
  const names = members.map((member) => member.name);
  return {
    ...clarityProtectedFetch,
    id,
    secret_name: names.length === 1 ? names[0] : null,
    delivery: {},
    card: {
      ...clarityWithReasonAndCommand.card,
      secret_name: names.length === 1 ? names[0] : null,
      secret_names: names,
      protected_secret_names: names,
      protection: 'protected',
      egress: null,
      source_selector: { env: names },
      grant_options: [{
        grant_id: `grt_${id}`,
        default_ttl_seconds: 300,
        session_binding_default: true,
        member_count: names.length,
        member_snapshot: names,
        member_fields: members,
        unlock_material: names.map((name) => ({ name, kind: 'static', envelope: { ciphertext: 'c2VhbGVk', nonce: 'bm9uY2U=', wrap_meta: '{}' } })),
      }],
    },
  };
};
const oneWithFields = withFields('vrq_fields', [warehouse]);
const severalWithFields = withFields('vrq_fields_several', [warehouse, deployLogin]);

const designFrames = frames([
  {
    name: 'access',
    title: '审批 · Agent 想使用一个密钥（有用途说明与命令）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(clarityWithReasonAndCommand),
    click: review,
    render: page,
  },
  {
    name: 'access-command-only',
    title: '审批 · 仅命令（未提供用途说明）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(clarityCommandOnly),
    click: review,
    render: page,
  },
  {
    name: 'access-silent',
    title: '审批 · 未提供用途与命令（明确提示静默）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(claritySilent),
    click: review,
    render: page,
  },
  {
    name: 'access-protected-fetch',
    title: '审批 · 保护档 Fetch（有用途说明与目标请求）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(clarityProtectedFetch),
    click: review,
    render: page,
  },
  {
    name: 'access-phone',
    title: '审批 · 有用途说明与命令 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(clarityWithReasonAndCommand),
    click: review,
    render: phone,
  },
  {
    name: 'access-command-only-phone',
    title: '审批 · 仅命令 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(clarityCommandOnly),
    click: review,
    render: phone,
  },
  {
    name: 'access-silent-phone',
    title: '审批 · 未提供用途与命令 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(claritySilent),
    click: review,
    render: phone,
  },
  {
    name: 'access-protected-fetch-phone',
    title: '审批 · 保护档 Fetch · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(clarityProtectedFetch),
    click: review,
    render: phone,
  },
  {
    name: 'access-fields',
    title: '审批 · 一个多字段密钥，名字很长',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(oneWithFields),
    click: review,
    render: page,
  },
  {
    name: 'access-fields-several',
    title: '审批 · 几个多字段密钥，名字很长',
    width: 1192,
    height: 960,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(severalWithFields),
    click: review,
    render: page,
  },
  {
    name: 'access-fields-phone',
    title: '审批 · 一个多字段密钥，名字很长 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(oneWithFields),
    click: review,
    render: phone,
  },
  {
    name: 'access-fields-several-phone',
    title: '审批 · 几个多字段密钥，名字很长 · 手机',
    width: 390,
    height: 960,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(severalWithFields),
    click: review,
    render: phone,
  },
  {
    name: 'access-skill',
    title: '审批 · 技能 deploy-aws 想使用它的一组密钥',
    width: 1192,
    height: 960,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(skillAccessRequest),
    click: review,
    render: page,
  },
  {
    name: 'sign',
    title: '审批 · Agent 想签名一笔以太坊交易',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(signRequest),
    click: review,
    render: page,
  },
  {
    name: 'delete',
    title: '审批 · Agent 想删除一个密钥',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(deleteRequest),
    click: review,
    render: page,
  },
  {
    name: 'access-phone-narrow',
    title: '审批 · 使用密钥 · 窄屏手机（360px）',
    width: 360,
    height: 800,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(accessRequest),
    click: review,
    render: phone,
  },
  {
    name: 'sign-phone',
    title: '审批 · 签名 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(signRequest),
    click: review,
    render: phone,
  },
  {
    name: 'ended',
    title: '审批 · 卡片开着时，请求已在别处处理',
    width: 1000,
    height: 360,
    status: 'shipped',
    fixtures: vaultFixtures(),
    render: ended,
  },
  {
    name: 'ended-phone',
    title: '审批 · 卡片开着时，请求已在别处处理 · 手机',
    width: 390,
    height: 480,
    status: 'shipped',
    fixtures: vaultFixtures(),
    render: ended,
  },
  {
    name: 'summary-row',
    title: '审批 · 新的 Bitcoin 签名请求：列表摘要带密钥名和保护档，点审阅才读取完整请求',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: summaryFixtures({ ok: true, request: signRequest }),
    render: page,
  },
  {
    name: 'summary-row-unnamed',
    title: '审批 · 摘要不带名称（名称过长）：仍是「签名请求 · 点审阅查看详情」，标出保护档',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: summaryFixtures({ ok: true, request: signRequest }, { ...signSummary, secret_name: null }),
    render: page,
  },
  {
    name: 'summary-read-failed',
    title: '审批 · 完整请求读取失败：没有审批按钮，可重试',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: summaryFixtures({ ok: false, code: 'internal' }),
    click: review,
    render: page,
  },
]);

export default designFrames;
