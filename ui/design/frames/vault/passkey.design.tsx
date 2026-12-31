// Approved by the owner 2026-12-16 (「Passkey 的图我看了，可以」): reset and change the Vault's Passkey.
// All Avibe-side settings, reset, change, and lost-passkey frames render the shipped VaultSettingsDialog,
// vault-passkey-views, and VaultProtectedUnlock components with fixtures; only the four external
// sandbox.avibe.bot tap cards remain in kit/vault-passkey.tsx.
// Desktop first, then phone; zh. Synthetic data only.
// Settled with the Vault lane: a member (can_manage_instance, not the owner) opens 保护档设置 and sees the
// Passkey's status with no button: reset and change are the instance owner's alone. A Vault set up before
// v3.2.6 (no setup record, unanimous Protected rows) starts the change at tap 1, which attests the old root.
// The 「上次更换没有完成」 note shows only while the staged change exists (five minutes), with no new state.
// 「通行密钥丢了？」 opens the one answer (lost-*) from two places: the settings row and the Protected
// unlock panel (unlock-lost-link).
import { Dialog, DialogContent } from '@/components/ui/dialog';
import {
  VaultPasskeyChangeConfirmingView,
  VaultPasskeyChangeVerifyView,
  VaultPasskeySettingsView,
} from '@/components/ui/vault-passkey-views';
import { VaultProtectedUnlock } from '@/components/ui/vault-protected-unlock';
import { VaultSettingsDialog } from '@/components/ui/vault-settings-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import type { VaultPasskeyStatus } from '@/context/ApiContext';
import type { useProtectedVault } from '@/lib/useProtectedVault';

import { frames, type FrameSpec } from '../../frame';
import { SandboxCard } from '../../kit/vault-passkey';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { vaultApi, vaultFixtures } from './fixtures';

const HOST = 'max-app.avibe.bot';
const N = 5;
const noop = () => {};

const PASSKEY_NONE: VaultPasskeyStatus = {
  configured: false,
  protected_count: 0,
  can_reset: false,
  reset_blocked_reason: null,
  can_change: false,
  change_blocked_reason: 'no_protected_items',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};
const PASSKEY_PROTECTED: VaultPasskeyStatus = {
  configured: true,
  protected_count: N,
  key_count: 1,
  max_keys: 2,
  can_add: true,
  add_blocked_reason: null,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};
const PASSKEY_EMPTY: VaultPasskeyStatus = {
  configured: true,
  protected_count: 0,
  key_count: 1,
  max_keys: 2,
  can_add: true,
  add_blocked_reason: null,
  can_reset: true,
  reset_blocked_reason: null,
  can_change: false,
  change_blocked_reason: 'no_protected_items',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};
const PASSKEY_LEGACY: VaultPasskeyStatus = {
  configured: true,
  protected_count: 3,
  key_count: 1,
  max_keys: 2,
  can_add: true,
  add_blocked_reason: null,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: true,
};
const PASSKEY_MEMBER: VaultPasskeyStatus = {
  configured: true,
  protected_count: N,
  key_count: 1,
  can_add: false,
  add_blocked_reason: 'not_owner',
  can_reset: false,
  reset_blocked_reason: 'not_owner',
  can_change: false,
  change_blocked_reason: 'not_owner',
  staged_change_state: null,
  is_owner: false,
  legacy: false,
};

const fixtures = vaultFixtures(vaultApi({ grants: [], requests: [] }));
const passkeyFixtures = (passkey: VaultPasskeyStatus, extraApi: Record<string, unknown> = {}) =>
  vaultFixtures({ ...vaultApi({ grants: [], requests: [], passkey }), ...extraApi });

const desk = (overlay: React.ReactNode) => consolePage(<><VaultsPage />{overlay}</>);
const phone = (overlay: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{overlay}</>);
const shippedSettings = () => <VaultSettingsDialog open onOpenChange={noop} />;
const shippedDialog = (content: React.ReactNode) => (
  <Dialog open onOpenChange={noop}>
    <DialogContent className="max-w-md gap-0 p-0" closeLabel="关闭">
      {content}
    </DialogContent>
  </Dialog>
);
const shippedSettingsWithNote = (rowNote: 'changed' | 'interrupted-created') =>
  shippedDialog(
    <VaultPasskeySettingsView
      loading={false}
      saving={false}
      unlockWindow="600"
      strict={false}
      passkey={PASSKEY_PROTECTED}
      rowNote={rowNote}
      error={null}
      onUnlockWindowChange={noop}
      onStrictChange={noop}
      onStartChange={noop}
      onStartReset={noop}
      onOpenLost={noop}
    />,
  );

const D = { width: 1192, height: 820 };
const P = { width: 390, height: 844 };
const sandboxBase = { status: 'approved' as const, route: '/vaults', fixtures, themes: ['light' as const] };
const shippedBase = { status: 'shipped' as const, route: '/vaults', themes: ['light' as const] };

const tap1 = (isPhone = false) => (
  <SandboxCard
    phone={isPhone}
    step="更换通行密钥 · 第 1 次，共 3 次"
    title="用旧通行密钥确认"
    host={HOST}
    facts={[{ label: '保护档条目', value: `${N} 个，原样不变` }]}
    button="用旧通行密钥确认"
  />
);
const tap2 = (isPhone = false) => (
  <SandboxCard
    phone={isPhone}
    step="更换通行密钥 · 第 2 次，共 3 次"
    title="创建新的通行密钥"
    host={HOST}
    facts={[{ label: '旧通行密钥', value: '试开成功前照常能用' }]}
    button="创建新的通行密钥"
  />
);
const tap3 = (isPhone = false) => (
  <SandboxCard
    phone={isPhone}
    step="更换通行密钥 · 第 3 次，共 3 次"
    title="用新通行密钥试开"
    host={HOST}
    facts={[{ label: '试开成功后', value: '旧通行密钥停用' }]}
    button="用新通行密钥试开"
  />
);

type Vault = ReturnType<typeof useProtectedVault>;
const idle = () => Promise.resolve();
const no = () => Promise.reject(new Error('design frame'));
const locked: Vault = {
  status: 'locked', error: null, setError: noop, refresh: idle, setupPasskey: idle, unlockPasskey: idle,
  sealValue: no, sealHdWallet: no, signProtectedRequest: no, approveProtectedRelease: no, revealProtectedSecret: no,
  afterCreated: noop, lock: noop, lockAndResetForPolicyChange: noop, clearAfterPasskeyReset: noop,
  discardAndRefresh: idle, hasPasskey: () => true, passkeyUsableHere: () => true,
};

const designFrames: FrameSpec[] = frames([
  // 1. Settings, each state a person can be in (shipped)
  {
    ...shippedBase, ...D, name: 'settings-none', title: '设置 · 还没有设置通行密钥',
    fixtures: passkeyFixtures(PASSKEY_NONE),
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, ...D, name: 'settings-protected', title: '设置 · 已设置，有保护档条目',
    themes: ['light', 'dark'],
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, ...D, name: 'settings-empty', title: '设置 · 已设置，没有保护档条目：可以重置',
    fixtures: passkeyFixtures(PASSKEY_EMPTY),
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, ...D, name: 'settings-legacy', title: '设置 · 旧版本（v3.2.6 之前）设置的通行密钥',
    fixtures: passkeyFixtures(PASSKEY_LEGACY),
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, ...D, name: 'settings-member', title: '设置 · 不是所有者的成员：只能看，不能更换或重置',
    fixtures: passkeyFixtures(PASSKEY_MEMBER),
    render: desk(shippedSettings()),
  },
  // 2. Reset (shipped)
  {
    ...shippedBase, ...D, name: 'reset-confirm', title: '重置通行密钥 · 确认',
    fixtures: passkeyFixtures(PASSKEY_EMPTY),
    click: ['role=button[name="{t:vaults.settings.passkey.reset}"]'],
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, ...D, name: 'reset-done', title: '重置通行密钥 · 之后：回到设置，还没有设置',
    fixtures: passkeyFixtures(PASSKEY_EMPTY, {
      'POST /api/vault/passkey/reset': { ok: true, reset: true, passkey: PASSKEY_NONE },
    }),
    click: [
      'role=button[name="{t:vaults.settings.passkey.reset}"]',
      'role=button[name="{t:vaults.settings.passkey.resetDialog.confirm}"]',
    ],
    render: desk(shippedSettings()),
  },
  // 3. Change (Avibe surfaces shipped; external sandbox.avibe.bot cards approved)
  {
    ...shippedBase, ...D, name: 'change-intro', title: '更换通行密钥 · 第 1 步',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    click: ['role=button[name="{t:vaults.settings.passkey.change}"]'],
    render: desk(shippedSettings()),
  },
  { ...sandboxBase, ...D, name: 'change-tap1', title: '更换通行密钥 · sandbox.avibe.bot · 用旧通行密钥确认', render: () => tap1() },
  { ...sandboxBase, ...D, name: 'change-tap2', title: '更换通行密钥 · sandbox.avibe.bot · 创建新的', render: () => tap2() },
  {
    ...shippedBase, ...D, name: 'change-verify', title: '更换通行密钥 · 第 2 步：试开',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: desk(shippedDialog(<VaultPasskeyChangeVerifyView busy={false} error={null} onCancel={noop} onVerify={noop} />)),
  },
  { ...sandboxBase, ...D, name: 'change-tap3', title: '更换通行密钥 · sandbox.avibe.bot · 用新通行密钥试开', render: () => tap3() },
  {
    ...shippedBase, ...D, name: 'change-confirming', title: '更换通行密钥 · 结果没收到时：正在确认',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: desk(shippedDialog(<VaultPasskeyChangeConfirmingView />)),
  },
  {
    ...shippedBase, ...D, name: 'change-done', title: '更换通行密钥 · 完成：回到设置',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: desk(shippedSettingsWithNote('changed')),
  },
  {
    ...shippedBase, ...D, name: 'change-left-early', title: '更换通行密钥 · 创建新的之前离开：旧的照常能用',
    fixtures: passkeyFixtures({ ...PASSKEY_PROTECTED, staged_change_state: 'pending' }),
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, ...D, name: 'change-left-after-create', title: '更换通行密钥 · 创建新的之后、试开之前离开：旧的照常能用',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: desk(shippedSettingsWithNote('interrupted-created')),
  },
  // 4. Lost (shipped)
  {
    ...shippedBase, ...D, name: 'lost-protected', title: '通行密钥丢了 · 有保护档条目',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    click: ['role=button[name="{t:vaults.settings.passkey.lostLink}"]'],
    render: desk(shippedSettings()),
  },
  {
    ...shippedBase, width: 560, height: 520, name: 'unlock-lost-link', title: '保护档解锁面板 · 下面的「通行密钥丢了？」通往同一个答案',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: () => (
      <div className="mx-auto w-full max-w-lg p-6">
        <VaultProtectedUnlock vault={locked} secretName="STRIPE_LIVE_KEY" onContinueInBrowser={noop} />
      </div>
    ),
  },
  {
    ...shippedBase, ...D, name: 'lost-empty', title: '通行密钥丢了 · 没有保护档条目：直接重置',
    fixtures: passkeyFixtures(PASSKEY_EMPTY),
    click: ['role=button[name="{t:vaults.settings.passkey.lostLink}"]'],
    render: desk(shippedSettings()),
  },
  // Phone
  {
    ...shippedBase, ...P, name: 'phone-settings-protected', title: '手机 · 设置 · 有保护档条目',
    themes: ['light', 'dark'],
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: phone(shippedSettings()),
  },
  {
    ...shippedBase, ...P, name: 'phone-settings-empty', title: '手机 · 设置 · 没有保护档条目',
    fixtures: passkeyFixtures(PASSKEY_EMPTY),
    render: phone(shippedSettings()),
  },
  {
    ...shippedBase, ...P, name: 'phone-reset-confirm', title: '手机 · 重置通行密钥 · 确认',
    fixtures: passkeyFixtures(PASSKEY_EMPTY),
    click: ['role=button[name="{t:vaults.settings.passkey.reset}"]'],
    render: phone(shippedSettings()),
  },
  {
    ...shippedBase, ...P, name: 'phone-change-intro', title: '手机 · 更换通行密钥 · 第 1 步',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    click: ['role=button[name="{t:vaults.settings.passkey.change}"]'],
    render: phone(shippedSettings()),
  },
  { ...sandboxBase, ...P, name: 'phone-change-tap1', title: '手机 · sandbox.avibe.bot · 用旧通行密钥确认', render: () => tap1(true) },
  {
    ...shippedBase, ...P, name: 'phone-change-verify', title: '手机 · 更换通行密钥 · 第 2 步：试开',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: phone(shippedDialog(<VaultPasskeyChangeVerifyView busy={false} error={null} onCancel={noop} onVerify={noop} />)),
  },
  {
    ...shippedBase, ...P, name: 'phone-change-left-after-create', title: '手机 · 试开之前离开',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    render: phone(shippedSettingsWithNote('interrupted-created')),
  },
  {
    ...shippedBase, ...P, name: 'phone-lost-protected', title: '手机 · 通行密钥丢了 · 有保护档条目',
    fixtures: passkeyFixtures(PASSKEY_PROTECTED),
    click: ['role=button[name="{t:vaults.settings.passkey.lostLink}"]'],
    render: phone(shippedSettings()),
  },
]);

export default designFrames;
