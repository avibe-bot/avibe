// 2FA auto-detection (owner request 2026-12-15): the add form (and the Agent's secure-input card, the
// same form) and the edit dialog turn a field into a 2FA seed by itself when its name says so (GITHUB_TOTP,
// aws_2fa) or when an otpauth://totp/ link is pasted. The visible 「2FA 动态码」 mark shows it and one tap puts it
// back; a type chosen by hand is never changed by what is typed afterwards. Drawn with the shipped dialog
// on both tiers alike (Standard here); every value is synthetic.
import type { ReactNode } from 'react';

import { VaultSecretDialog } from '@/components/ui/vault-secret-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import { consolePage } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures, vaultSecrets } from './fixtures';

const noop = () => {};
const acmePortal = secret('ACME_PORTAL', {
  description: 'Acme 后台账号',
  default_field: 'password',
  fields: ['password', 'username'],
});
const fixtures = vaultFixtures(vaultApi({
  secrets: [...vaultSecrets, acmePortal],
  grants: [],
  requests: [],
  capabilities: { totp_standard: true, totp_protected: true },
}));

const create = () => <VaultSecretDialog open onOpenChange={noop} onCreated={noop} />;
const page = (dialog: () => ReactNode) => consolePage(<><VaultsPage />{dialog()}</>);
const editOf = (name: string) => [
  `li:has-text("${name}") >> role=button[name="{t:vaults.rowActions}"]`,
  'role=menuitem[name="{t:vaults.editSecret}"]',
];

const nameBox = 'role=textbox[name*="{t:vaults.dialog.name}"]';
const valueBox = '[aria-label="{t:vaults.dialog.value}"]';
const otpUri = 'otpauth://totp/Acme:demo@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Acme';

const typeName = (text: string) => ({ fill: nameBox, text });
const typeValue = (text: string) => ({ fill: valueBox, text });
const before = [typeName('ACME_API'), typeValue('sk_demo_0000')];
const byName = [typeName('GITHUB_TOTP'), typeValue('JBSWY3DPEHPK3PXP')];
const byValue = [typeName('ACME_LOGIN'), typeValue(otpUri)];
const editorAdd = [
  ...editOf('ACME_PORTAL'),
  'role=button[name="{t:vaults.fields.add}"]',
  { fill: 'role=textbox[name="{t:vaults.fields.newName}"]', text: 'aws_2fa' },
];

const desktop = { width: 1000, height: 1100, status: 'proposed' as const, themes: ['light' as const], fixtures };
const phone = { width: 390, height: 1400, status: 'proposed' as const, themes: ['light' as const], route: '/vaults', fixtures };

const designFrames = frames([
  { ...desktop, name: 'add-before-desktop', title: '添加密钥 · 普通名称 ACME_API 与普通值：保持普通值', click: before, render: create },
  { ...phone, name: 'add-before-phone', title: '手机 · 普通名称与普通值', click: before, render: page(create) },
  {
    ...desktop,
    name: 'add-by-name-desktop',
    title: '添加密钥 · 名称写成 GITHUB_TOTP：自动变成 2FA 动态码（值框着色、可扫二维码，再点一下「2FA 动态码」就改回普通值）',
    click: byName,
    render: create,
  },
  { ...phone, name: 'add-by-name-phone', title: '手机 · 名称 GITHUB_TOTP 自动变成 2FA 动态码', click: byName, render: page(create) },
  {
    ...desktop,
    name: 'add-by-value-desktop',
    title: '添加密钥 · 名称是普通的 ACME_LOGIN，粘贴 otpauth://totp 链接：自动变成 2FA 动态码，并实时预览',
    click: byValue,
    render: create,
  },
  { ...phone, name: 'add-by-value-phone', title: '手机 · 粘贴 otpauth://totp 链接后自动变成 2FA 动态码', click: byValue, render: page(create) },
  {
    name: 'editor-add-by-name-desktop',
    title: '编辑密钥 · 新增字段 aws_2fa：自动变成 2FA 动态码，等待填入密钥',
    width: 1192,
    height: 1100,
    status: 'proposed',
    themes: ['light'],
    route: '/vaults',
    fixtures,
    click: editorAdd,
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'editor-add-by-name-phone',
    title: '手机 · 编辑密钥新增字段 aws_2fa 自动变成 2FA 动态码',
    width: 390,
    height: 1100,
    status: 'proposed',
    themes: ['light'],
    route: '/vaults',
    fixtures,
    click: editorAdd,
    render: consolePage(<VaultsPage />),
  },
]);

export default designFrames;
