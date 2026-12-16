// Approved by the owner 2026-12-16 (「Passkey 的图我看了，可以」): reset and change the Vault's Passkey.
// The Vaults page is the shipped page; the dialog and the sandbox.avibe.bot cards are
// kit/vault-passkey.tsx. Desktop first, then phone; zh. Synthetic data only.
// Settled with the Vault lane: a member (can_manage_instance, not the owner) opens 保护档设置 and sees the
// Passkey's status with no button: reset and change are the instance owner's alone. A Vault set up before
// v3.2.6 (no setup record, unanimous Protected rows) starts the change at tap 1, which attests the old root.
// The 「上次更换没有完成」 note shows only while the staged change exists (five minutes), with no new state.
// 「通行密钥丢了？」 opens the one answer (lost-*) from two places: the settings row and the Protected
// unlock panel (unlock-lost-link).
import { VaultProtectedUnlock } from '@/components/ui/vault-protected-unlock';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import type { useProtectedVault } from '@/lib/useProtectedVault';

import { frames, type FrameSpec } from '../../frame';
import {
  ChangeConfirming,
  ChangeIntro,
  ChangeVerify,
  Lost,
  LostLinkUnder,
  PasskeySettings,
  ResetConfirm,
  SandboxCard,
  type PasskeyState,
  type RowNote,
} from '../../kit/vault-passkey';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { vaultApi, vaultFixtures } from './fixtures';

const fixtures = vaultFixtures(vaultApi({ grants: [], requests: [] }));
const HOST = 'max-app.avibe.bot';
const N = 5;

const desk = (overlay: React.ReactNode) => consolePage(<><VaultsPage />{overlay}</>);
const phone = (overlay: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{overlay}</>);

const D = { width: 1192, height: 820 };
const P = { width: 390, height: 844 };
const base = { status: 'approved' as const, route: '/vaults', fixtures, themes: ['light' as const] };

const settings = (state: PasskeyState, note?: RowNote) => <PasskeySettings state={state} note={note} />;
const SET: PasskeyState = { kind: 'set', protectedCount: N };
const EMPTY: PasskeyState = { kind: 'set', protectedCount: 0 };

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
  status: 'locked', error: null, setError: () => {}, refresh: idle, setupPasskey: idle, unlockPasskey: idle,
  sealValue: no, sealHdWallet: no, signProtectedRequest: no, approveProtectedRelease: no, revealProtectedSecret: no,
  afterCreated: () => {}, lock: () => {}, lockAndResetForPolicyChange: () => {}, discardAndRefresh: idle,
  hasPasskey: () => true, passkeyUsableHere: () => true,
};

const designFrames: FrameSpec[] = frames([
  // 1. Settings, each state a person can be in
  { ...base, ...D, name: 'settings-none', title: '设置 · 还没有设置通行密钥', render: desk(settings({ kind: 'none' })) },
  { ...base, ...D, name: 'settings-protected', title: '设置 · 已设置，有保护档条目：可以更换', themes: ['light', 'dark'], render: desk(settings(SET)) },
  { ...base, ...D, name: 'settings-empty', title: '设置 · 已设置，没有保护档条目：可以重置', render: desk(settings(EMPTY)) },
  { ...base, ...D, name: 'settings-legacy', title: '设置 · 旧版本（v3.2.6 之前）设置的通行密钥：看起来一样，可以更换', render: desk(settings({ kind: 'set', protectedCount: 3, legacy: true })) },
  { ...base, ...D, name: 'settings-member', title: '设置 · 不是所有者的成员：只能看，不能更换或重置', render: desk(settings({ kind: 'member', protectedCount: N })) },
  // 2. Reset
  { ...base, ...D, name: 'reset-confirm', title: '重置通行密钥 · 确认', render: desk(<ResetConfirm />) },
  { ...base, ...D, name: 'reset-done', title: '重置通行密钥 · 之后：回到设置，还没有设置', render: desk(settings({ kind: 'none' }, 'reset')) },
  // 3. Change
  { ...base, ...D, name: 'change-intro', title: '更换通行密钥 · 第 1 步', render: desk(<ChangeIntro protectedCount={N} />) },
  { ...base, ...D, name: 'change-tap1', title: '更换通行密钥 · sandbox.avibe.bot · 用旧通行密钥确认', render: () => tap1() },
  { ...base, ...D, name: 'change-tap2', title: '更换通行密钥 · sandbox.avibe.bot · 创建新的', render: () => tap2() },
  { ...base, ...D, name: 'change-verify', title: '更换通行密钥 · 第 2 步：试开', render: desk(<ChangeVerify />) },
  { ...base, ...D, name: 'change-tap3', title: '更换通行密钥 · sandbox.avibe.bot · 用新通行密钥试开', render: () => tap3() },
  { ...base, ...D, name: 'change-confirming', title: '更换通行密钥 · 结果没收到时：正在确认', render: desk(<ChangeConfirming />) },
  { ...base, ...D, name: 'change-done', title: '更换通行密钥 · 完成：回到设置', render: desk(settings(SET, 'changed')) },
  { ...base, ...D, name: 'change-left-early', title: '更换通行密钥 · 创建新的之前离开：旧的照常能用', render: desk(settings(SET, 'interrupted')) },
  { ...base, ...D, name: 'change-left-after-create', title: '更换通行密钥 · 创建新的之后、试开之前离开：旧的照常能用', render: desk(settings(SET, 'interrupted-created')) },
  // 4. Lost
  { ...base, ...D, name: 'lost-protected', title: '通行密钥丢了 · 有保护档条目', render: desk(<Lost protectedCount={N} />) },
  {
    ...base, width: 560, height: 520, name: 'unlock-lost-link', title: '保护档解锁面板 · 下面的「通行密钥丢了？」通往同一个答案',
    render: () => (
      <div className="mx-auto w-full max-w-lg p-6">
        <LostLinkUnder><VaultProtectedUnlock vault={locked} secretName="STRIPE_LIVE_KEY" onContinueInBrowser={() => {}} /></LostLinkUnder>
      </div>
    ),
  },
  { ...base, ...D, name: 'lost-empty', title: '通行密钥丢了 · 没有保护档条目：直接重置', render: desk(<Lost protectedCount={0} />) },
  // Phone
  { ...base, ...P, name: 'phone-settings-protected', title: '手机 · 设置 · 有保护档条目', themes: ['light', 'dark'], render: phone(settings(SET)) },
  { ...base, ...P, name: 'phone-settings-empty', title: '手机 · 设置 · 没有保护档条目', render: phone(settings(EMPTY)) },
  { ...base, ...P, name: 'phone-reset-confirm', title: '手机 · 重置通行密钥 · 确认', render: phone(<ResetConfirm />) },
  { ...base, ...P, name: 'phone-change-intro', title: '手机 · 更换通行密钥 · 第 1 步', render: phone(<ChangeIntro protectedCount={N} />) },
  { ...base, ...P, name: 'phone-change-tap1', title: '手机 · sandbox.avibe.bot · 用旧通行密钥确认', render: () => tap1(true) },
  { ...base, ...P, name: 'phone-change-verify', title: '手机 · 更换通行密钥 · 第 2 步：试开', render: phone(<ChangeVerify />) },
  { ...base, ...P, name: 'phone-change-left-after-create', title: '手机 · 试开之前离开', render: phone(settings(SET, 'interrupted-created')) },
  { ...base, ...P, name: 'phone-lost-protected', title: '手机 · 通行密钥丢了 · 有保护档条目', render: phone(<Lost protectedCount={N} />) },
]);

export default designFrames;
