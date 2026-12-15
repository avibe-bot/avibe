// Design frames for one-way Standard -> Protected conversion of signing keys & HD wallets
// (owner request 2026-12-14 23:13; Product decisions 23:31–23:48).
// Covers every required surface in zh, phone (390x844) & desktop (1280x820), light theme:
//   1. Row menu entry 「改为保护档」 on a Standard HD wallet (`wallet-menu-*`)
//   2. Step 1 confirmation dialog for local signing key (`key-step1-*`) & HD wallet (`wallet-step1-*`)
//   3. Step 1 sandbox.avibe.bot card for local key & HD wallet (`sandbox-key-step1-*`, `sandbox-wallet-step1-*`)
//   4. Step 2 in-sheet verification prompt inside the same dialog (`wallet-step2-*`)
//   5. Step 2 sandbox.avibe.bot test-signature confirmation card (`sandbox-wallet-step2-*`)
//   6. After-state of converted Protected HD wallet: identical addresses, always-ask on all accounts, zero phrase export (`wallet-after-*`)
//   7. Refused case for MPC/external signing key (`refused-mpc-*`)
//   8. Updated truthful Standard-custody copy surfaces requested by Product (`copy-onboarding-vault-*`,
//      `copy-hd-import-standard-desktop`, `copy-totp-standard-desktop`, `copy-always-ask-help-desktop`)
//   9. Edit dialog's locked-fields line, Standard vs Protected (`edit-locked-hint-standard-desktop`,
//      `edit-locked-hint-protected-desktop`)
import { VaultHdWalletDialog } from '@/components/ui/vault-hd-wallet-detail';
import { VaultSecretDialog } from '@/components/ui/vault-secret-dialog';
import { VaultStandardUpgradeDialog } from '@/components/ui/vault-standard-upgrade-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import type { VaultRequest } from '@/context/ApiContext';

import { frames } from '../../frame';
import { VaultOnboardingTipCard } from '../../kit/VaultOnboardingTipCard';
import { VaultStandardUpgradeSandboxCard } from '../../kit/VaultStandardUpgradeSandboxCard';
import { IMPORTED_ADDRESSES } from '../../kit/vault-mnemonic/data';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, syntheticAddresses, vaultApi, vaultFixtures } from './fixtures';
import { walletAccounts, walletSecret } from './mnemonic/fixtures';

const noop = () => {};

const standardWallet = walletSecret(walletAccounts);
const protectedWallet = {
  ...walletSecret(walletAccounts.map((acc) => ({ ...acc, always_ask: true }))),
  protection: 'protected' as const,
};

const localEthKey = secret('ETH_HOT_KEY', {
  kind: 'keypair',
  protection: 'standard',
  signer_kind: 'local',
  description: '测试网合约部署（公开合成测试密钥）',
  tags: ['crypto'],
  signing_addresses: syntheticAddresses,
  bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'],
  use_count: 3,
});

const protectedEthKey = secret('ETH_COLD_KEY', {
  kind: 'keypair',
  protection: 'protected',
  signer_kind: 'local',
  description: '主网冷签名密钥（公开合成测试密钥）',
  tags: ['crypto'],
  signing_addresses: syntheticAddresses,
  bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'],
  use_count: 1,
});

const mpcKey = secret('MPC_TREASURY_KEY', {
  kind: 'keypair',
  protection: 'standard',
  signer_kind: 'mpc',
  description: '外部托管多签密钥（不可改为本机保护档）',
  tags: ['crypto'],
  signing_addresses: syntheticAddresses,
  bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'],
  use_count: 2,
});

const walletPageFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [standardWallet, localEthKey, mpcKey],
    grants: [],
    requests: [],
    capabilities: { totp_standard: true, totp_protected: true },
  }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
  '/api/dependencies': {
    deps: [{ id: 'avault', kind: 'tool', required: true, installed: true, version: '0.1.19', status: 'ready' }],
  },
});

const protectedKeyFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [protectedEthKey, localEthKey],
    grants: [],
    requests: [],
    capabilities: { totp_standard: true, totp_protected: true },
  }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
});

const protectedWalletFixtures = vaultFixtures({
  ...vaultApi({
    secrets: [protectedWallet, localEthKey, mpcKey],
    grants: [],
    requests: [],
    capabilities: { totp_standard: true, totp_protected: true },
  }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
  '/api/sessions/ses-deploy': { id: 'ses-deploy', title: '测试网部署合约' },
  '/api/sessions/ses-grid': { id: 'ses-grid', title: '网格交易' },
});

const totpCreateRequest: VaultRequest = {
  id: 'vrq_totp_copy_preview',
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
  created_at: '2026-12-14T10:00:00Z',
  decided_at: null,
  message_id: null,
  expires_at: null,
};

const overPhone = (overlay: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{overlay}</>);
const overDesktop = (overlay: React.ReactNode) => consolePage(<><VaultsPage />{overlay}</>);

const keyStep1Dialog = (
  <VaultStandardUpgradeDialog
    open
    secretName="ETH_HOT_KEY"
    secretKind="keypair"
    isWallet={false}
    fieldCount={0}
    tags={['crypto']}
    step={1}
    onConfirm={noop}
    onClose={noop}
  />
);

const walletStep1Dialog = (
  <VaultStandardUpgradeDialog
    open
    secretName="AGENT_WALLET"
    secretKind="keypair"
    isWallet
    accountCount={3}
    fieldCount={0}
    tags={['crypto']}
    step={1}
    onConfirm={noop}
    onClose={noop}
  />
);

const walletStep2Dialog = (
  <VaultStandardUpgradeDialog
    open
    secretName="AGENT_WALLET"
    secretKind="keypair"
    isWallet
    accountCount={3}
    fieldCount={0}
    tags={['crypto']}
    step={2}
    onConfirm={noop}
    onClose={noop}
  />
);

const walletAfterDialog = (
  <VaultHdWalletDialog
    secret={protectedWallet}
    open
    onOpenChange={noop}
    onChanged={noop}
  />
);

const walletAccount0Addresses = {
  eth: IMPORTED_ADDRESSES[0].eth,
  btc_taproot: IMPORTED_ADDRESSES[0].btc_taproot,
  solana: IMPORTED_ADDRESSES[0].solana,
};

const localKeyAddresses = {
  eth: syntheticAddresses.eth,
  btc_taproot: syntheticAddresses.btc_taproot,
};

const designFrames = frames([
  // 1. Row menu on Standard HD wallet
  {
    name: 'wallet-menu-phone',
    title: '钱包改为保护档 · 列表行「…」菜单入口 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: ['li:has-text("AGENT_WALLET") >> role=button[name="{t:vaults.rowActions}"]'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'wallet-menu-desktop',
    title: '钱包改为保护档 · 列表行「…」菜单入口 · 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: ['li:has-text("AGENT_WALLET") >> role=button[name="{t:vaults.rowActions}"]'],
    render: consolePage(<VaultsPage />),
  },

  // 2a. Step 1 confirmation dialog — local signing key
  {
    name: 'key-step1-phone',
    title: '签名密钥改为保护档 · 第 1 步确认弹窗 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: overPhone(keyStep1Dialog),
  },
  {
    name: 'key-step1-desktop',
    title: '签名密钥改为保护档 · 第 1 步确认弹窗 · 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: overDesktop(keyStep1Dialog),
  },

  // 2b. Step 1 confirmation dialog — HD wallet
  {
    name: 'wallet-step1-phone',
    title: '助记词钱包改为保护档 · 第 1 步确认弹窗 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: overPhone(walletStep1Dialog),
  },
  {
    name: 'wallet-step1-desktop',
    title: '助记词钱包改为保护档 · 第 1 步确认弹窗 · 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: overDesktop(walletStep1Dialog),
  },

  // 3a. Step 1 sandbox.avibe.bot card — local signing key
  {
    name: 'sandbox-key-step1-phone',
    title: '签名密钥改为保护档 · 第 1 步 sandbox.avibe.bot 确认卡 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => (
      <VaultStandardUpgradeSandboxCard
        secretName="ETH_HOT_KEY"
        keyFacts={{ mode: 'keypair-secp256k1', addresses: localKeyAddresses }}
        step={1}
        compact
      />
    ),
  },
  {
    name: 'sandbox-key-step1-desktop',
    title: '签名密钥改为保护档 · 第 1 步 sandbox.avibe.bot 确认卡 · 桌面',
    width: 1280,
    height: 820,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => (
      <VaultStandardUpgradeSandboxCard
        secretName="ETH_HOT_KEY"
        keyFacts={{ mode: 'keypair-secp256k1', addresses: localKeyAddresses }}
        step={1}
      />
    ),
  },

  // 3b. Step 1 sandbox.avibe.bot card — HD wallet
  {
    name: 'sandbox-wallet-step1-phone',
    title: '助记词钱包改为保护档 · 第 1 步 sandbox.avibe.bot 确认卡 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => (
      <VaultStandardUpgradeSandboxCard
        secretName="AGENT_WALLET"
        keyFacts={{ mode: 'hd-seed', enabledAccountCount: 3, addresses: walletAccount0Addresses }}
        step={1}
        compact
      />
    ),
  },
  {
    name: 'sandbox-wallet-step1-desktop',
    title: '助记词钱包改为保护档 · 第 1 步 sandbox.avibe.bot 确认卡 · 桌面',
    width: 1280,
    height: 820,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => (
      <VaultStandardUpgradeSandboxCard
        secretName="AGENT_WALLET"
        keyFacts={{ mode: 'hd-seed', enabledAccountCount: 3, addresses: walletAccount0Addresses }}
        step={1}
      />
    ),
  },

  // 4. Step 2 in-sheet verification prompt (same dialog, before Standard copy is deleted)
  {
    name: 'wallet-step2-phone',
    title: '钱包改为保护档 · 第 2 步同弹窗试签提示 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: overPhone(walletStep2Dialog),
  },
  {
    name: 'wallet-step2-desktop',
    title: '钱包改为保护档 · 第 2 步同弹窗试签提示 · 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: overDesktop(walletStep2Dialog),
  },

  // 5. Step 2 sandbox.avibe.bot test-signature confirmation card
  {
    name: 'sandbox-wallet-step2-phone',
    title: '钱包改为保护档 · 第 2 步 sandbox.avibe.bot 试签确认卡 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => (
      <VaultStandardUpgradeSandboxCard
        secretName="AGENT_WALLET"
        keyFacts={{ mode: 'hd-seed', enabledAccountCount: 3, addresses: walletAccount0Addresses }}
        step={2}
        compact
      />
    ),
  },
  {
    name: 'sandbox-wallet-step2-desktop',
    title: '钱包改为保护档 · 第 2 步 sandbox.avibe.bot 试签确认卡 · 桌面',
    width: 1280,
    height: 820,
    status: 'approved',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => (
      <VaultStandardUpgradeSandboxCard
        secretName="AGENT_WALLET"
        keyFacts={{ mode: 'hd-seed', enabledAccountCount: 3, addresses: walletAccount0Addresses }}
        step={2}
      />
    ),
  },

  // 6. After-state: converted Protected HD wallet detail (same addresses, always-ask on all accounts, zero phrase export)
  {
    name: 'wallet-after-phone',
    title: '钱包改为保护档 · 完成态（保护档钱包详情：地址不变、无导出助记词）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: protectedWalletFixtures,
    render: overPhone(walletAfterDialog),
  },
  {
    name: 'wallet-after-desktop',
    title: '钱包改为保护档 · 完成态（保护档钱包详情：地址不变、无导出助记词）· 桌面',
    width: 1280,
    height: 960,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: protectedWalletFixtures,
    render: overDesktop(walletAfterDialog),
  },

  // 7. Refused case: external / MPC signing key
  {
    name: 'refused-mpc-phone',
    title: '钱包改为保护档 · 拒绝态（MPC/外部签名密钥）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: ['li:has-text("MPC_TREASURY_KEY") >> role=button[name="{t:vaults.rowActions}"]'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'refused-mpc-desktop',
    title: '钱包改为保护档 · 拒绝态（MPC/外部签名密钥）· 桌面',
    width: 1280,
    height: 820,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: ['li:has-text("MPC_TREASURY_KEY") >> role=button[name="{t:vaults.rowActions}"]'],
    render: consolePage(<VaultsPage />),
  },

  // 8. Updated truthful Standard-custody copy surfaces (Product 2026-12-14 23:36 & 23:48)
  {
    name: 'copy-onboarding-vault-phone',
    title: '标准档口径更新 · 首页保险库小技巧卡（vault.why）· 手机',
    width: 390,
    height: 220,
    status: 'shipped',
    themes: ['light'],
    route: '/',
    fixtures: walletPageFixtures,
    render: () => <VaultOnboardingTipCard />,
  },
  {
    name: 'copy-onboarding-vault-desktop',
    title: '标准档口径更新 · 首页保险库小技巧卡（vault.why）· 桌面',
    width: 860,
    height: 180,
    status: 'shipped',
    themes: ['light'],
    route: '/',
    fixtures: walletPageFixtures,
    render: () => <VaultOnboardingTipCard />,
  },
  {
    name: 'copy-hd-import-standard-desktop',
    title: '标准档口径更新 · 选标准档导入助记词钱包（standardTierLine）· 桌面',
    width: 860,
    height: 1060,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: [
      'role=radio[name="{t:vaults.dialog.kindKeypair}"]',
      'role=radio[name="{t:vaults.hd.chainMnemonic}"]',
      'role=radio[name="{t:vaults.dialog.signingImport}"]',
    ],
    render: () => <VaultSecretDialog open onOpenChange={noop} onCreated={noop} />,
  },
  {
    name: 'copy-totp-standard-desktop',
    title: '标准档口径更新 · 标准档 TOTP 2FA 托管说明（custodyNoticeStandard）· 桌面',
    width: 860,
    height: 920,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    render: () => <VaultSecretDialog open request={totpCreateRequest} onOpenChange={noop} onCreated={noop} />,
  },
  {
    name: 'copy-always-ask-help-desktop',
    title: '标准档口径更新 · 签名密钥「每次签名都要我确认」说明（alwaysAskSignHelp）· 桌面',
    width: 1192,
    height: 940,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: [
      'li:has-text("ETH_HOT_KEY") >> role=button[name="{t:vaults.rowActions}"]',
      'role=menuitem[name="{t:vaults.editSecret}"]',
      'role=dialog >> role=button[name="{t:vaults.dialog.moreInfo}"] >> nth=0',
    ],
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'copy-always-ask-help-phone',
    title: '标准档口径更新 · 签名密钥「每次签名都要我确认」说明（alwaysAskSignHelp）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: [
      'li:has-text("ETH_HOT_KEY") >> role=button[name="{t:vaults.rowActions}"]',
      'role=menuitem[name="{t:vaults.editSecret}"]',
      'role=dialog >> role=button[name="{t:vaults.dialog.moreInfo}"] >> nth=0',
    ],
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'edit-locked-hint-standard-desktop',
    title: '编辑密钥 · 标准档的锁定项说明：名称、类型不可修改 · 桌面',
    width: 1192,
    height: 940,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: walletPageFixtures,
    click: [
      'li:has-text("ETH_HOT_KEY") >> role=button[name="{t:vaults.rowActions}"]',
      'role=menuitem[name="{t:vaults.editSecret}"]',
    ],
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'edit-locked-hint-protected-desktop',
    title: '编辑密钥 · 保护档的锁定项说明：名称、类型、保护级别不可修改 · 桌面',
    width: 1192,
    height: 940,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: protectedKeyFixtures,
    click: [
      'li:has-text("ETH_COLD_KEY") >> role=button[name="{t:vaults.rowActions}"]',
      'role=menuitem[name="{t:vaults.editSecret}"]',
    ],
    render: consolePage(<VaultsPage />),
  },
]);

export default designFrames;
