// Shipped design frames for Standard-tier owner view & copy (owner decision 2026-12-12).
// Renders shipped VaultsPage, VaultStandardRevealDialog, and VaultStandardRevealSetupDialog.
import { VaultStandardRevealDialog, VaultStandardRevealSetupDialog } from '@/components/ui/vault-standard-reveal-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import { phoneShell } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures } from './fixtures';

const noop = () => {};

const proxyPassword = secret('PHONE_PROXY_PASSWORD', {
  protection: 'standard',
  description: '手机代理密码',
  tags: ['proxy'],
  use_count: 1,
  last_used_at: '2026-12-12T04:12:00Z',
});

const proxyAccount = secret('PROXY_ACCOUNT', {
  protection: 'standard',
  description: '代理账号登录',
  tags: ['proxy'],
  default_field: 'password',
  fields: ['username', 'password'],
  use_count: 4,
});

const listFixtures = vaultFixtures({
  ...vaultApi({ secrets: [proxyPassword, proxyAccount], grants: [], requests: [] }),
  '/api/vault/vmk': { ok: true, exists: true, wrap_meta: '{"v":1}' },
});

const overPhone = (dialog: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{dialog}</>);

const designFrames = frames([
  {
    name: 'menu-phone',
    title: '标准档 · 列表行「…」菜单顶部「查看或复制值」· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: listFixtures,
    click: ['role=button[name="{t:vaults.rowActions}"] >> nth=0'],
    render: phoneShell('/vaults', <VaultsPage />),
  },
  {
    name: 'value-masked-phone',
    title: '标准档 · 验证后值面板（默认打码）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: listFixtures,
    render: overPhone(
      <VaultStandardRevealDialog
        open
        secretName="PHONE_PROXY_PASSWORD"
        description="手机代理密码"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'demo-synth-value-01' }]}
        onClose={noop}
      />,
    ),
  },
  {
    name: 'value-copied-phone',
    title: '标准档 · 验证后已复制状态 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: listFixtures,
    click: ['role=button[name="{t:vaults.standardReveal.copy}"]'],
    render: overPhone(
      <VaultStandardRevealDialog
        open
        secretName="PHONE_PROXY_PASSWORD"
        description="手机代理密码"
        defaultField="value"
        items={[{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'demo-synth-value-01' }]}
        onClose={noop}
      />,
    ),
  },
  {
    name: 'multi-field-phone',
    title: '标准档 · 多字段值面板 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: listFixtures,
    render: overPhone(
      <VaultStandardRevealDialog
        open
        secretName="PROXY_ACCOUNT"
        description="代理账号登录"
        defaultField="password"
        items={[
          { field: 'username', name: 'PROXY_ACCOUNT.username', value: 'demo-user-01' },
          { field: 'password', name: 'PROXY_ACCOUNT', value: 'demo-synth-pass-02' },
        ]}
        onClose={noop}
      />,
    ),
  },
  {
    name: 'no-passkey-phone',
    title: '标准档 · 未设置通行密钥引导（方案 A）· 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: listFixtures,
    render: overPhone(
      <VaultStandardRevealSetupDialog
        open
        secretName="PHONE_PROXY_PASSWORD"
        onStartSetup={noop}
        onClose={noop}
      />,
    ),
  },
]);

export default designFrames;
