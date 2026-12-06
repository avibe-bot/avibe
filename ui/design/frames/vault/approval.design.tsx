// The one approval dialog (VaultApprovalDialog around VaultApprovalCard) as the Vaults page's Review opens
// it: an agent asks to use a secret, a skill asks for its tagged set, an agent asks to sign or to delete.
// The chat cards and the floating approval bar open the same dialog.
import type { VaultRequest } from '@/context/ApiContext';
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { accessRequest, deleteRequest, pendingRequestsUnfoldedStorage, signRequest, skillAccessRequest, vaultApi, vaultFixtures } from './fixtures';

const page = consolePage(<VaultsPage />);
const phone = phoneShell('/vaults', <VaultsPage />);
// The shell adopts the instance's saved language, so an `--lang en` capture needs `/api/config` to match.
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pending = (request: VaultRequest) => vaultFixtures({
  ...vaultApi({ grants: [], requests: [request] }),
  '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
}, { storage: pendingRequestsUnfoldedStorage });
const review = ['role=button[name="{t:vaults.requests.review}"]'];

// A new Bitcoin signing request as a list carries it (protected Bitcoin contract rev0.4 §4.3, #3871):
// no card, delivery or session, but its key's name and tier, so the row reads like a Taproot one. A
// name too long for the summary is withheld and the row keeps the generic line. The row offers only
// Review; the dialog reads it in full first.
const signSummary: VaultRequest = {
  ...signRequest, id: 'vrq_btc', secret_name: 'BTC_COLD_KEY', protection: 'protected', requester: null, delivery: null, message_id: null, card: null, session: null,
};
const summaryFixtures = (full: unknown, summary: VaultRequest = signSummary) =>
  vaultFixtures({ ...vaultApi({ grants: [], requests: [summary] }), '/api/vault/requests/vrq_btc': full }, { storage: pendingRequestsUnfoldedStorage });

const designFrames = frames([
  {
    name: 'access',
    title: '审批 · Agent 想使用一个密钥',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(accessRequest),
    click: review,
    render: page,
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
    name: 'access-phone',
    title: '审批 · 使用密钥 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/vaults',
    fixtures: pending(accessRequest),
    click: review,
    render: phone,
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
