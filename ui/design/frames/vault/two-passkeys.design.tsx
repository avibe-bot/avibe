// The Protected vault with two independent passkeys, on Avibe's pages (approved by the owner 2026-12-29,
// 「照这页做」). Each surface is where it is today: the shipped Vaults page with one line under
// its title, the shipped 保护档设置 with a list where its one passkey row was, and the shipped first-time
// setup with new words (`copy`). What the buttons open is vault/two-passkeys-window.
// Desktop and phone; zh. Synthetic data only.
//   notice-*     the one line on the page: one passkey (closed once, gone for good), one that stopped working
//   settings-*   the list: one, two, just added, a place the browser did not name; for a member, only how many
//   lost-*       「通行密钥丢了？」 with two
// There is no reminder on a timer anywhere. A passkey's line in settings is the only place its last use shows.
import type { ReactNode } from 'react';

import { Dialog, DialogContent } from '@/components/ui/dialog';
import { VaultPasskeyLostView, VaultPasskeySettingsView } from '@/components/ui/vault-passkey-views';
import { VaultProtectedUnlock } from '@/components/ui/vault-protected-unlock';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import type { VaultPasskeyStatus } from '@/context/ApiContext';
import type { useProtectedVault } from '@/lib/useProtectedVault';

import { frames, type FrameSpec } from '../../frame';
import { VaultKeyLostView, VaultKeyNotice, VaultKeysSection, VaultKeysStatus } from '../../kit/vault-two-passkeys';
import { DESIGN_NOW } from '../../shell/clock';
import { PatchedScreen } from '../../shell/PatchedScreen';
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { answered, asked, quiet } from './two-passkeys-fixtures';
import {
  first,
  firstDead,
  firstDrifted,
  firstSameDay,
  PROTECTED_COUNT as N,
  replacement,
  second,
  secondInApple,
  secondInUse,
  secondJustNow,
  secondUnplaced,
} from './two-passkeys-keys';

const noop = () => {};

/** The page's header row, whose only h1 is the title. */
const underHeader = (root: HTMLElement) => root.querySelector('h1')?.parentElement?.parentElement ?? null;

const page = (notice: ReactNode, overlay?: ReactNode) => (
  <>
    {notice ? (
      <PatchedScreen patches={[{ key: 'notice', find: underHeader, place: 'after', node: notice }]}>
        <VaultsPage />
      </PatchedScreen>
    ) : <VaultsPage />}
    {overlay}
  </>
);

/** One state on a desktop and on a phone. */
function both(name: string, title: string, fixtures: WorkbenchFixtures, content: ReactNode, extra: Partial<FrameSpec> = {}): FrameSpec[] {
  const base = { status: 'approved' as const, route: '/vaults', fixtures, ...extra };
  return [
    { ...base, name, title, width: 1192, height: 820, render: consolePage(content) },
    { ...base, name: `phone-${name}`, title: `手机 · ${title}`, width: 390, height: 844, render: phoneShell('/vaults', content) },
  ];
}

const dialog = (content: ReactNode) => (
  <Dialog open onOpenChange={noop}>
    <DialogContent className="max-w-md gap-0 p-0" closeLabel="关闭">{content}</DialogContent>
  </Dialog>
);

/** 保护档设置 as shipped, without its own passkey row, and the list in that row's place. */
const settings = (keys: ReactNode) => dialog(
  <>
    <VaultPasskeySettingsView
      loading={false} saving={false} unlockWindow="600" strict={false} passkey={null} rowNote={null} error={null}
      onUnlockWindowChange={noop} onStrictChange={noop} onStartChange={noop} onStartReset={noop} onOpenLost={noop}
    />
    {keys}
  </>,
);

const onePasskey = <VaultKeyNotice state={{ kind: 'one' }} />;
const stopped = <VaultKeyNotice state={{ kind: 'stopped', failed: firstDead, other: secondInUse }} />;
const drifted = <VaultKeyNotice state={{ kind: 'drifted', failed: firstDrifted, other: second }} />;

const REPLACED = '已重新加密，旧通行密钥已停用，留着不碍事。先在你的其他设备上试开一次保险库。';
const onlyOne: VaultPasskeyStatus = {
  configured: true, protected_count: N, can_reset: false, reset_blocked_reason: 'protected_items_exist',
  can_change: true, change_blocked_reason: null, staged_change_state: null, is_owner: true, legacy: false,
};
const sameDayTagged: VaultPasskeyStatus = {
  configured: true,
  protected_count: N,
  key_count: 2,
  max_keys: 2,
  keys: [
    {
      id: 'vaf_same_day_1',
      provider_id: null,
      independence: 'unverified',
      created_at: firstSameDay.createdAt,
      last_verified_at: new Date(DESIGN_NOW).toISOString(),
      name_tag: '3f9c',
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    },
    {
      id: 'vaf_same_day_2',
      provider_id: null,
      independence: 'unverified',
      created_at: secondUnplaced.createdAt,
      last_verified_at: new Date(DESIGN_NOW).toISOString(),
      name_tag: 'a1b2',
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    },
  ],
  can_add: false,
  add_blocked_reason: 'max_keys',
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};
const addedUnplaced: VaultPasskeyStatus = {
  configured: true,
  protected_count: N,
  key_count: 2,
  max_keys: 2,
  keys: [
    {
      id: 'vaf_added_unplaced_1',
      provider_id: null,
      independence: 'unverified',
      created_at: first.createdAt,
      last_verified_at: first.last.at,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: true,
    },
    {
      id: 'vaf_added_unplaced_2',
      provider_id: null,
      independence: 'unverified',
      created_at: secondUnplaced.createdAt,
      last_verified_at: secondUnplaced.last.at,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    },
  ],
  can_add: false,
  add_blocked_reason: 'max_keys',
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};
const revokeRollbackPending: VaultPasskeyStatus = {
  configured: true,
  protected_count: N,
  key_count: 1,
  max_keys: 2,
  keys: [
    {
      id: 'vaf_remaining_after_revoke',
      provider_id: '1password',
      independence: 'verified',
      created_at: second.createdAt,
      last_verified_at: second.last.at,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    },
  ],
  revoke_rollback_pending: true,
  can_add: false,
  add_blocked_reason: 'revoke_rollback_pending',
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: false,
  change_blocked_reason: 'revoke_rollback_pending',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

type Vault = ReturnType<typeof useProtectedVault>;
const idle = () => Promise.resolve();
const no = () => Promise.reject(new Error('design frame'));
const vault = (status: Vault['status']): Vault => ({
  status, error: null, setError: noop, refresh: idle, setupPasskey: idle, unlockPasskey: idle,
  sealValue: no, sealHdWallet: no, signProtectedRequest: no, approveProtectedRelease: no, revealProtectedSecret: no,
  afterCreated: noop, lock: noop, lockAndResetForPolicyChange: noop, clearAfterPasskeyReset: noop,
  discardAndRefresh: idle, hasPasskey: () => true, passkeyUsableHere: () => true,
});

// The first-time setup reads these today; only the words change.
const setupCopy: WorkbenchFixtures['copy'] = {
  'vaults.protectedUnlock.passkeyUnrecoverableWarning': {
    zh: '以后随时可以在设置里加第二把。',
    en: 'You can add a second one in settings at any time.',
  },
  'vaults.protectedUnlock.passkeyAck': {
    zh: '我明白，只用 1 把时一旦它出故障或丢失，保护档条目无法找回。',
    en: 'I understand that with only one, if it fails or is lost, Protected entries cannot be recovered.',
  },
  'vaults.protectedUnlock.addPasskey': { zh: '添加通行密钥', en: 'Add a passkey' },
};
const LOST_ONE = { zh: '保护档条目只能用这个通行密钥打开，也只能用它更换。', en: 'Protected entries open only with this passkey, and only it can change them.' };
const lostCopy: WorkbenchFixtures['copy'] = {
  'vaults.settings.passkey.lostDialog.protectedFactOnlyKey_one': LOST_ONE,
  'vaults.settings.passkey.lostDialog.protectedFactOnlyKey_other': LOST_ONE,
};
const setup = (name: string, title: string, click?: FrameSpec['click']): FrameSpec[] => {
  const base = {
    status: 'approved' as const,
    fixtures: { ...quiet, copy: setupCopy },
    click,
    // The width of the dialog it stands in (vault/protected-unlock/setup).
    render: () => (
      <div className="mx-auto w-full max-w-lg p-6 max-md:p-4">
        <VaultProtectedUnlock vault={vault('needs-setup')} onContinueInBrowser={noop} />
      </div>
    ),
  };
  return [
    { ...base, name, title, width: 560, height: 540 },
    { ...base, name: `phone-${name}`, title: `手机 · ${title}`, width: 390, height: 600 },
  ];
};

const designFrames = frames([
  // 1. One passkey
  ...setup('setup', '首次设置 · 实话写在勾选那一句里'),
  ...setup('setup-ready', '首次设置 · 勾完就能用，不拦着要第二把', ['role=checkbox']),
  ...both('notice-one', '保险库 · 只有一把时，页顶一行', quiet, page(onePasskey)),
  ...both('notice-one-closed', '保险库 · 关掉以后：这一行不再出现', quiet, page(null)),
  ...both('settings-one', '保护档设置 · 一把', quiet, page(null, settings(<VaultKeysSection keys={[first]} protectedCount={N} />))),
  {
    name: 'settings-one-old-desktop', title: '保护档设置 · 一把 · 旧版桌面 App：在浏览器中添加', width: 1192, height: 820,
    status: 'approved', route: '/vaults', fixtures: quiet,
    render: consolePage(page(null, settings(<VaultKeysSection keys={[first]} protectedCount={N} addLabel="在浏览器中添加" />))),
  },
  ...both('settings-add-left', '保护档设置 · 添加到一半离开', quiet, page(null, settings(
    <VaultKeysSection
      keys={[first]} protectedCount={N}
      note={{ done: '上次添加没有完成，原来的通行密钥照常能用。', aside: '那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。' }}
    />,
  ))),

  ...both('lost-one', '通行密钥丢了 · 一把（今天的样子，不说条数）', { ...quiet, copy: lostCopy }, page(null, dialog(
    <VaultPasskeyLostView passkey={onlyOne} onClose={noop} onProceedReset={noop} />,
  ))),

  // 2. Two passkeys
  ...both('settings-added', '保护档设置 · 刚加好第二把', quiet, page(null, settings(
    <VaultKeysSection
      keys={[first, secondJustNow]} protectedCount={N} badge={{ keyId: 'second', text: '已添加' }}
      note={{ done: '两把通行密钥都已可用，平时用哪一把都可以打开保险库。' }}
    />,
  ))),
  ...both('settings-added-unplaced', '保护档设置 · 浏览器没说第二把存在哪里：用创建日期称呼它', quiet, page(null, dialog(
    <VaultPasskeySettingsView
      loading={false}
      saving={false}
      unlockWindow="600"
      strict={false}
      passkey={addedUnplaced}
      rowNote="added"
      highlightedKeyId="vaf_added_unplaced_2"
      error={null}
      twoPasskeysEnabled
      onUnlockWindowChange={noop}
      onStrictChange={noop}
      onStartChange={noop}
      onStartAdd={noop}
      onStartReset={noop}
      onOpenLost={noop}
    />,
  )), { status: 'shipped' }),
  ...both('settings-added-unrecorded', '保护档设置 · 他说第一把不在苹果「密码」里，第二把就存在那里', quiet, page(null, settings(
    <VaultKeysSection
      keys={[first, secondInApple]} protectedCount={N} badge={{ keyId: 'second', text: '已添加' }}
      note={{ done: '两把通行密钥都已可用，平时用哪一把都可以打开保险库。' }}
    />,
  ))),
  ...both('settings-same-day', '保护档设置 · 两把都只有日期、又是同一天建的：加上时间', quiet, page(null, settings(
    <VaultKeysSection keys={[firstSameDay, secondUnplaced]} protectedCount={N} />,
  ))),
  ...both('settings-same-day-tags', '保护档设置 · 两把都只有日期、又是同一天建的：显示 4 位十六进制标签', quiet, page(null, dialog(
    <VaultPasskeySettingsView
      loading={false}
      saving={false}
      unlockWindow="600"
      strict={false}
      passkey={sameDayTagged}
      rowNote={null}
      error={null}
      twoPasskeysEnabled
      onUnlockWindowChange={noop}
      onStrictChange={noop}
      onStartChange={noop}
      onStartReset={noop}
      onOpenLost={noop}
    />,
  )), { status: 'shipped' }),
  ...both('settings-two', '保护档设置 · 两把，平常的一天', quiet, page(null, settings(<VaultKeysSection keys={[first, second]} protectedCount={N} />))),
  ...both('settings-member', '保护档设置 · 不是所有者：只看到有几把', quiet, page(null, settings(
    <VaultKeysStatus keyCount={2} protectedCount={N} />,
  ))),
  ...both('lost-two', '通行密钥丢了 · 两把（从解锁面板打开）', quiet, page(null, dialog(<VaultKeyLostView toSettings />))),
  ...both('lost-two-in-settings', '通行密钥丢了 · 两把（从设置里打开）', quiet, page(null, dialog(<VaultKeyLostView toSettings={false} />))),

  // 3. One of the two has changed
  ...both('asked', '保险库 · Agent 在等一次批准（今天的样子）', asked, page(null), { status: 'shipped' }),
  ...both('notice-stopped', '保险库 · 那次批准已完成，页顶说哪一把打不开了', answered, page(stopped)),
  ...both('settings-stopped', '保护档设置 · 一把已失效', answered, page(stopped, settings(<VaultKeysSection keys={[firstDead, secondInUse]} protectedCount={N} />))),
  ...both('notice-drifted', '保险库 · 查看标准档密钥时提前发现', quiet, page(drifted)),
  ...both('settings-drifted', '保护档设置 · 一把可能已失效', quiet, page(drifted, settings(<VaultKeysSection keys={[firstDrifted, second]} protectedCount={N} />))),

  // 4. Changed
  ...both('settings-replaced', '保护档设置 · 刚换好', quiet, page(null, settings(
    <VaultKeysSection
      keys={[replacement, secondInUse]} protectedCount={N} badge={{ keyId: 'third', text: '已更换' }}
      note={{ done: REPLACED }}
    />,
  ))),
  ...both('settings-replaced-only', '保护档设置 · 只有一把，刚换好', quiet, page(null, settings(
    <VaultKeysSection
      keys={[replacement]} protectedCount={N} badge={{ keyId: 'third', text: '已更换' }}
      note={{ done: REPLACED }}
    />,
  ))),
  ...both('settings-revoked', '保护档设置 · 旧的已作废，暂时只剩一把', quiet, page(null, settings(
    <VaultKeysSection
      keys={[secondInUse]} protectedCount={N}
      note={{ done: '已重新加密，旧的那把已作废。' }}
    />,
  ))),
  ...both('settings-revoke-rollback-pending', '保护档设置 · 作废旧通行密钥后待验证，行内「现在打开一次」', quiet, page(null, dialog(
    <VaultPasskeySettingsView
      loading={false}
      saving={false}
      unlockWindow="600"
      strict={false}
      passkey={revokeRollbackPending}
      rowNote="revoked"
      error={null}
      twoPasskeysEnabled
      onUnlockWindowChange={noop}
      onStrictChange={noop}
      onStartChange={noop}
      onStartAdd={noop}
      onUnlockNow={noop}
      onStartReset={noop}
      onOpenLost={noop}
    />,
  )), { status: 'shipped' }),
  ...both('settings-revoke-rollback-pending-busy', '保护档设置 · 作废旧通行密钥后待验证，正在打开（禁用态）', quiet, page(null, dialog(
    <VaultPasskeySettingsView
      loading={false}
      saving={false}
      unlockWindow="600"
      strict={false}
      passkey={revokeRollbackPending}
      rowNote="revoked"
      error={null}
      twoPasskeysEnabled
      unlocking
      onUnlockWindowChange={noop}
      onStrictChange={noop}
      onStartChange={noop}
      onStartAdd={noop}
      onUnlockNow={noop}
      onStartReset={noop}
      onOpenLost={noop}
    />,
  )), { status: 'shipped' }),
]);

export default designFrames;
