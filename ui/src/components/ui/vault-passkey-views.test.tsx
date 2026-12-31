// @vitest-environment jsdom

import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, within } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyKeySummary, VaultPasskeyStatus } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { VaultPasskeyHandoff } from '@/lib/vaultBrowserHandoff';
import { Dialog } from './dialog';
import {
  VaultPasskeyChangeIntroView,
  VaultPasskeyChangeVerifyView,
  VaultPasskeySettingsView,
  type VaultPasskeyRowNote,
} from './vault-passkey-views';
import { VaultKeyNotice } from './vault-key-notice';

function makeI18n(lng: 'en' | 'zh' = 'zh') {
  const inst = createInstance();
  void inst.use(initReactI18next).init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

const makeKey = (overrides: Partial<VaultPasskeyKeySummary> = {}): VaultPasskeyKeySummary => ({
  id: 'vaf_1',
  provider_id: null,
  independence: 'unverified',
  created_at: new Date(2026, 11, 29, 9, 15).toISOString(),
  last_verified_at: null,
  status: 'active',
  verified_browser_count: 1,
  verified_device_count: 1,
  is_legacy: false,
  ...overrides,
});

function renderSettings(
  keys: VaultPasskeyKeySummary[],
  lng: 'en' | 'zh' = 'zh',
  opts: {
    twoPasskeysEnabled?: boolean;
    rowNote?: VaultPasskeyRowNote;
    highlightedKeyId?: string | null;
    passkeyOverrides?: Partial<VaultPasskeyStatus>;
    needsBrowserForAdd?: boolean;
    passkeyHandoff?: VaultPasskeyHandoff | null;
    prfFallback?: boolean;
    entryIssue?: 'address' | 'browser' | null;
    actionBusy?: boolean;
    unlocking?: boolean;
    onUnlockNow?: () => void;
  } = {},
) {
  const passkey: VaultPasskeyStatus = {
    configured: true,
    protected_count: 3,
    key_count: keys.length,
    max_keys: 2,
    keys,
    can_reset: false,
    can_change: true,
    can_add: keys.length < 2,
    is_owner: true,
    ...opts.passkeyOverrides,
  };
  return render(
    <I18nextProvider i18n={makeI18n(lng)}>
      <Dialog open>
        <VaultPasskeySettingsView
          loading={false}
          saving={false}
          unlockWindow="600"
          strict={false}
          passkey={passkey}
          rowNote={opts.rowNote ?? null}
          highlightedKeyId={opts.highlightedKeyId ?? null}
          error={null}
          twoPasskeysEnabled={opts.twoPasskeysEnabled ?? true}
          needsBrowserForAdd={opts.needsBrowserForAdd}
          passkeyHandoff={opts.passkeyHandoff}
          prfFallback={opts.prfFallback}
          entryIssue={opts.entryIssue}
          actionBusy={opts.actionBusy}
          unlocking={opts.unlocking}
          onUnlockWindowChange={vi.fn()}
          onStrictChange={vi.fn()}
          onStartChange={vi.fn()}
          onStartAdd={vi.fn()}
          onUnlockNow={opts.onUnlockNow}
          onStartReset={vi.fn()}
          onOpenLost={vi.fn()}
        />
      </Dialog>
    </I18nextProvider>,
  );
}

afterEach(() => {
  cleanup();
});

describe('VaultPasskeySettingsView same-day passkey name_tag', () => {
  const day1Morning = new Date(2026, 11, 29, 9, 15).toISOString();
  const day1Afternoon = new Date(2026, 11, 29, 14, 20).toISOString();
  const day0Morning = new Date(2026, 11, 28, 9, 15).toISOString();

  it('hides name_tag for a single-key vault', () => {
    const { container } = renderSettings([
      makeKey({ id: 'k1', created_at: day1Morning, name_tag: '3f9c' }),
    ]);
    const rows = container.querySelectorAll('li');
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).queryByText('3f9c')).toBeNull();
  });

  it('hides name_tag when two keys were created on different local days', () => {
    const { container } = renderSettings([
      makeKey({ id: 'k1', created_at: day0Morning, name_tag: '3f9c' }),
      makeKey({ id: 'k2', created_at: day1Afternoon, name_tag: 'a1b2' }),
    ]);
    const rows = container.querySelectorAll('li');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).queryByText('3f9c')).toBeNull();
    expect(within(rows[1]).queryByText('a1b2')).toBeNull();
  });

  it('hides name_tag when at least one same-day key has a known provider name', () => {
    const { container, rerender } = renderSettings([
      makeKey({ id: 'k1', provider_id: '1password', created_at: day1Morning, name_tag: '3f9c' }),
      makeKey({ id: 'k2', provider_id: null, created_at: day1Afternoon, name_tag: 'a1b2' }),
    ]);
    let rows = container.querySelectorAll('li');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).queryByText('3f9c')).toBeNull();
    expect(within(rows[1]).queryByText('a1b2')).toBeNull();

    const bothNamed: VaultPasskeyStatus = {
      configured: true,
      protected_count: 3,
      key_count: 2,
      max_keys: 2,
      keys: [
        makeKey({ id: 'k1', provider_id: '1password', created_at: day1Morning, name_tag: '3f9c' }),
        makeKey({ id: 'k2', provider_id: 'apple_passwords', created_at: day1Afternoon, name_tag: 'a1b2' }),
      ],
      can_reset: false,
      can_change: true,
      can_add: false,
      is_owner: true,
    };
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <Dialog open>
          <VaultPasskeySettingsView
            loading={false}
            saving={false}
            unlockWindow="600"
            strict={false}
            passkey={bothNamed}
            rowNote={null}
            error={null}
            twoPasskeysEnabled
            onUnlockWindowChange={vi.fn()}
            onStrictChange={vi.fn()}
            onStartChange={vi.fn()}
            onStartAdd={vi.fn()}
            onStartReset={vi.fn()}
            onOpenLost={vi.fn()}
          />
        </Dialog>
      </I18nextProvider>,
    );
    rows = container.querySelectorAll('li');
    expect(within(rows[0]).queryByText('3f9c')).toBeNull();
    expect(within(rows[1]).queryByText('a1b2')).toBeNull();
  });

  it('shows each key quiet 4-hex name_tag when two date-named keys share the same local day', () => {
    const { container } = renderSettings([
      makeKey({ id: 'k1', created_at: day1Morning, name_tag: '3f9c' }),
      makeKey({ id: 'k2', created_at: day1Afternoon, name_tag: 'A1B2' }),
    ]);
    const rows = container.querySelectorAll('li');
    expect(rows).toHaveLength(2);

    const tag1 = within(rows[0]).getByText('3f9c');
    const tag2 = within(rows[1]).getByText('a1b2');
    expect(tag1.className).toContain('font-mono');
    expect(tag1.className).toContain('text-2xs');
    expect(tag1.className).toContain('text-muted');
    expect(tag2.className).toContain('font-mono');
    expect(within(rows[0]).queryByText('a1b2')).toBeNull();
    expect(within(rows[1]).queryByText('3f9c')).toBeNull();
  });

  it('shows name_tag only for the valid key when a same-day sibling is legacy or malformed', () => {
    const { container, rerender } = renderSettings([
      makeKey({ id: 'k1', created_at: day1Morning, name_tag: '3f9c' }),
      makeKey({ id: 'k2', created_at: day1Afternoon, is_legacy: true, name_tag: null }),
    ]);
    let rows = container.querySelectorAll('li');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText('3f9c')).toBeTruthy();
    expect(rows[1].querySelector('.font-mono')).toBeNull();

    // Malformed tag on the sibling is also hidden.
    const passkeyMalformed: VaultPasskeyStatus = {
      configured: true,
      protected_count: 3,
      key_count: 2,
      max_keys: 2,
      keys: [
        makeKey({ id: 'k1', created_at: day1Morning, name_tag: '3f9c' }),
        makeKey({ id: 'k2', created_at: day1Afternoon, name_tag: 'not-hex' }),
      ],
      can_reset: false,
      can_change: true,
      can_add: false,
      is_owner: true,
    };
    rerender(
      <I18nextProvider i18n={makeI18n('zh')}>
        <Dialog open>
          <VaultPasskeySettingsView
            loading={false}
            saving={false}
            unlockWindow="600"
            strict={false}
            passkey={passkeyMalformed}
            rowNote={null}
            error={null}
            twoPasskeysEnabled
            onUnlockWindowChange={vi.fn()}
            onStrictChange={vi.fn()}
            onStartChange={vi.fn()}
            onStartAdd={vi.fn()}
            onStartReset={vi.fn()}
            onOpenLost={vi.fn()}
          />
        </Dialog>
      </I18nextProvider>,
    );
    rows = container.querySelectorAll('li');
    expect(within(rows[0]).getByText('3f9c')).toBeTruthy();
    expect(within(rows[1]).queryByText('not-hex')).toBeNull();
    expect(rows[1].querySelector('.font-mono')).toBeNull();
  });

  it('shows noteUnplaced only under the later-created key in a two-key vault and never under a single key', () => {
    const noteText = zh.vaults.settings.passkey.noteUnplaced;

    // Single unplaced non-legacy key: never shows noteUnplaced.
    const single = renderSettings([
      makeKey({ id: 'k1', provider_id: null, is_legacy: false, created_at: day1Morning }),
    ]);
    expect(single.queryByText(noteText)).toBeNull();
    single.unmount();

    // Two unplaced keys in chronological order: noteUnplaced appears ONLY under the later (2nd) key.
    const twoOrdered = renderSettings([
      makeKey({ id: 'k1', provider_id: null, is_legacy: false, created_at: day1Morning }),
      makeKey({ id: 'k2', provider_id: 'unknown', is_legacy: false, created_at: day1Afternoon }),
    ]);
    let rows = twoOrdered.container.querySelectorAll('li');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).queryByText(noteText)).toBeNull();
    expect(within(rows[1]).getByText(noteText)).toBeTruthy();
    twoOrdered.unmount();

    // Two unplaced keys in reverse array order: noteUnplaced still appears ONLY under the later-created key.
    const twoReversed = renderSettings([
      makeKey({ id: 'k2', provider_id: 'unknown', is_legacy: false, created_at: day1Afternoon }),
      makeKey({ id: 'k1', provider_id: null, is_legacy: false, created_at: day1Morning }),
    ]);
    rows = twoReversed.container.querySelectorAll('li');
    expect(within(rows[0]).getByText(noteText)).toBeTruthy();
    expect(within(rows[1]).queryByText(noteText)).toBeNull();
    twoReversed.unmount();

    // Exact same created_at tie: deterministic tie-break shows noteUnplaced only under row 2, never both.
    const twoTied = renderSettings([
      makeKey({ id: 'k1', provider_id: null, is_legacy: false, created_at: day1Morning }),
      makeKey({ id: 'k2', provider_id: null, is_legacy: false, created_at: day1Morning }),
    ]);
    rows = twoTied.container.querySelectorAll('li');
    expect(within(rows[0]).queryByText(noteText)).toBeNull();
    expect(within(rows[1]).getByText(noteText)).toBeTruthy();
  });

  it('uses shorter noteUnplacedJustAdded right after adding or replacing an unidentified-store key, and full noteUnplaced on ordinary visits', () => {
    const keys = [
      makeKey({ id: 'k1', provider_id: 'apple_passwords', is_legacy: false, created_at: day1Morning }),
      makeKey({ id: 'k2', provider_id: 'unknown', is_legacy: false, created_at: day1Afternoon }),
    ];

    // Just added (zh): omits the trailing "请自己确认它和第一把不在同一个位置。"
    const justAddedZh = renderSettings(keys, 'zh', { rowNote: 'added', highlightedKeyId: 'k2' });
    expect(justAddedZh.getByText(zh.vaults.settings.passkey.noteUnplacedJustAdded)).toBeTruthy();
    expect(justAddedZh.queryByText(zh.vaults.settings.passkey.noteUnplaced)).toBeNull();
    justAddedZh.unmount();

    // Just replaced (en): omits the trailing "make sure it isn't in the same place as the first one."
    const justReplacedEn = renderSettings(keys, 'en', { rowNote: 'changed', highlightedKeyId: 'k2' });
    expect(justReplacedEn.getByText(en.vaults.settings.passkey.noteUnplacedJustAdded)).toBeTruthy();
    expect(justReplacedEn.queryByText(en.vaults.settings.passkey.noteUnplaced)).toBeNull();
    justReplacedEn.unmount();

    // Ordinary visit (rowNote = null) or different highlighted key: full noteUnplaced remains.
    const ordinaryZh = renderSettings(keys, 'zh', { rowNote: null, highlightedKeyId: null });
    expect(ordinaryZh.getByText(zh.vaults.settings.passkey.noteUnplaced)).toBeTruthy();
    expect(ordinaryZh.queryByText(zh.vaults.settings.passkey.noteUnplacedJustAdded)).toBeNull();
    ordinaryZh.unmount();

    const otherHighlighted = renderSettings(keys, 'zh', { rowNote: 'changed', highlightedKeyId: 'k1' });
    expect(otherHighlighted.getByText(zh.vaults.settings.passkey.noteUnplaced)).toBeTruthy();
    expect(otherHighlighted.queryByText(zh.vaults.settings.passkey.noteUnplacedJustAdded)).toBeNull();
  });

  it('renders inline Open it now button beside noteRevokeRollbackPending only when actionable', () => {
    const onUnlockNow = vi.fn();
    const keys = [makeKey({ id: 'k1', provider_id: '1password', created_at: day1Morning })];

    const actionable = renderSettings(keys, 'zh', {
      passkeyOverrides: { revoke_rollback_pending: true, can_add: false, can_change: false },
      onUnlockNow,
    });
    expect(actionable.getByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeTruthy();
    const btn = actionable.getByRole('button', { name: zh.vaults.settings.passkey.openNow }) as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
    fireEvent.click(btn);
    expect(onUnlockNow).toHaveBeenCalledTimes(1);
    actionable.unmount();

    // Disabled without spinning Open it now while actionBusy (another action) is true.
    const busyView = renderSettings(keys, 'en', {
      passkeyOverrides: { revoke_rollback_pending: true, can_add: false, can_change: false },
      actionBusy: true,
      onUnlockNow,
    });
    const busyOpenBtn = busyView.getByRole('button', { name: en.vaults.settings.passkey.openNow }) as HTMLButtonElement;
    expect(busyOpenBtn.disabled).toBe(true);
    expect(busyOpenBtn.getAttribute('aria-busy')).toBeNull();
    expect(busyOpenBtn.querySelector('.animate-spin')).toBeNull();
    busyView.unmount();

    // When unlocking is true: spinner + aria-busy ONLY on Open it now; Change & Add are disabled without spinners.
    const unlockingView = renderSettings(keys, 'zh', {
      passkeyOverrides: { revoke_rollback_pending: true, can_add: false, can_change: false },
      unlocking: true,
      onUnlockNow,
    });
    const unlockBtn = unlockingView.getByRole('button', { name: zh.vaults.settings.passkey.openNow }) as HTMLButtonElement;
    const changeBtn = unlockingView.getByRole('button', { name: zh.vaults.settings.passkey.change }) as HTMLButtonElement;
    const addBtn = unlockingView.getByRole('button', { name: zh.vaults.settings.passkey.addSecond }) as HTMLButtonElement;
    expect(unlockBtn.disabled).toBe(true);
    expect(unlockBtn.getAttribute('aria-busy')).toBe('true');
    expect(unlockBtn.querySelector('.animate-spin')).not.toBeNull();
    expect(unlockBtn.className).toContain("max-md:after:content-['']");
    expect(changeBtn.disabled).toBe(true);
    expect(changeBtn.querySelector('.animate-spin')).toBeNull();
    expect(addBtn.disabled).toBe(true);
    expect(addBtn.querySelector('.animate-spin')).toBeNull();
    expect(unlockingView.queryByText(zh.vaults.settings.passkey.noteRevokeRollbackPendingStage1)).toBeNull();
    unlockingView.unmount();

    // Stage 1 (twoPasskeysEnabled=false): uses Stage-1 copy without add/change promise in both EN and ZH,
    // and hides the inline Open it now action.
    const twoKeys = [
      makeKey({ id: 'k1', provider_id: 'apple_passwords', created_at: day1Morning }),
      makeKey({ id: 'k2', provider_id: '1password', created_at: day1Afternoon }),
    ];
    for (const [lng, dict] of [
      ['en', en],
      ['zh', zh],
    ] as const) {
      const stage1Rollback = renderSettings(twoKeys, lng, {
        twoPasskeysEnabled: false,
        passkeyOverrides: { revoke_rollback_pending: true, can_add: false, can_change: false },
        onUnlockNow,
      });
      expect(stage1Rollback.getByText(dict.vaults.settings.passkey.noteRevokeRollbackPendingStage1)).toBeTruthy();
      expect(stage1Rollback.queryByText(dict.vaults.settings.passkey.noteRevokeRollbackPending)).toBeNull();
      expect(stage1Rollback.queryByRole('button', { name: dict.vaults.settings.passkey.openNow })).toBeNull();
      stage1Rollback.unmount();

      const stage1Member = renderSettings([], lng, {
        twoPasskeysEnabled: false,
        passkeyOverrides: { is_owner: false, key_count: 2, can_add: false, can_change: false, can_reset: false },
      });
      expect(stage1Member.getByText(dict.vaults.settings.passkey.noteMemberStage1)).toBeTruthy();
      expect(stage1Member.queryByText(dict.vaults.settings.passkey.noteMember)).toBeNull();
      stage1Member.unmount();

      const stage2Member = renderSettings([], lng, {
        twoPasskeysEnabled: true,
        passkeyOverrides: { is_owner: false, key_count: 2, can_add: false, can_change: false, can_reset: false },
      });
      expect(stage2Member.getByText(dict.vaults.settings.passkey.noteMember)).toBeTruthy();
      expect(stage2Member.queryByText(dict.vaults.settings.passkey.noteMemberStage1)).toBeNull();
      stage2Member.unmount();
    }

    // VaultKeyNotice drifted banner: Stage-1 (unset) omits change advice in EN & ZH; Stage-2 includes it.
    try {
      vi.unstubAllEnvs();
      const enOff = render(
        <I18nextProvider i18n={makeI18n('en')}>
          <VaultKeyNotice state={{ kind: 'drifted', failed: twoKeys[0], other: twoKeys[1] }} onAction={vi.fn()} />
        </I18nextProvider>,
      );
      expect(
        enOff.getByText(
          '"Apple Passwords" gave a different key and may no longer open Protected. Try opening with 1Password.',
        ),
      ).toBeTruthy();
      expect(enOff.queryByText(/and change it now/)).toBeNull();
      enOff.unmount();

      const zhOff = render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <VaultKeyNotice state={{ kind: 'drifted', failed: twoKeys[0], other: twoKeys[1] }} onAction={vi.fn()} />
        </I18nextProvider>,
      );
      expect(
        zhOff.getByText(
          '「苹果「密码」」给的钥匙变了，它可能已经打不开保护档。建议现在用 1Password 试开。',
        ),
      ).toBeTruthy();
      expect(zhOff.queryByText(/并更换它/)).toBeNull();
      zhOff.unmount();

      vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
      const enOn = render(
        <I18nextProvider i18n={makeI18n('en')}>
          <VaultKeyNotice state={{ kind: 'drifted', failed: twoKeys[0], other: twoKeys[1] }} onAction={vi.fn()} />
        </I18nextProvider>,
      );
      expect(
        enOn.getByText(
          '"Apple Passwords" gave a different key and may no longer open Protected. Test with 1Password and change it now.',
        ),
      ).toBeTruthy();
      enOn.unmount();

      const zhOn = render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <VaultKeyNotice state={{ kind: 'drifted', failed: twoKeys[0], other: twoKeys[1] }} onAction={vi.fn()} />
        </I18nextProvider>,
      );
      expect(
        zhOn.getByText(
          '「苹果「密码」」给的钥匙变了，它可能已经打不开保护档。建议现在用 1Password 试开并更换它。',
        ),
      ).toBeTruthy();
      zhOn.unmount();
    } finally {
      vi.unstubAllEnvs();
    }

    // Visible in browser-handoff mode (calls browser handoff via onUnlockNow), hidden only when blockedByEntry.
    const browserView = renderSettings(keys, 'zh', {
      passkeyOverrides: { revoke_rollback_pending: true },
      needsBrowserForAdd: true,
      onUnlockNow,
    });
    expect(browserView.getByRole('button', { name: zh.vaults.settings.passkey.openNow })).toBeTruthy();
    browserView.unmount();

    const blockedView = renderSettings(keys, 'zh', {
      passkeyOverrides: { revoke_rollback_pending: true },
      entryIssue: 'address',
      onUnlockNow,
    });
    expect(blockedView.queryByRole('button', { name: zh.vaults.settings.passkey.openNow })).toBeNull();
  });

  it('always labels the Add button addSecond (never addInBrowser) and shows the fallback note when passkeyHandoff is fallback', () => {
    const keys = [makeKey({ id: 'vaf_1', provider_id: 'apple_passwords' })];

    // Even when needsBrowserForAdd is true (desktop handoff), the button label stays addSecond and no failure note shows.
    const desktopView = renderSettings(keys, 'zh', {
      needsBrowserForAdd: true,
      passkeyHandoff: 'desktop',
    });
    expect(desktopView.getByRole('button', { name: zh.vaults.settings.passkey.addSecond })).toBeTruthy();
    expect(desktopView.queryByText(zh.vaults.settings.passkey.changeDialog.browserNote)).toBeNull();
    expect(desktopView.queryByText(zh.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeNull();
    desktopView.unmount();

    // After an in-app failure (fallback), shows browserFallbackNote; with prfFallback, shows browserPrfFallbackNote.
    const fallbackView = renderSettings(keys, 'zh', {
      needsBrowserForAdd: true,
      passkeyHandoff: 'fallback',
      prfFallback: false,
    });
    expect(fallbackView.getByRole('button', { name: zh.vaults.settings.passkey.addSecond })).toBeTruthy();
    expect(fallbackView.getByText(zh.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeTruthy();
    fallbackView.unmount();

    const prfFallbackView = renderSettings(keys, 'zh', {
      needsBrowserForAdd: true,
      passkeyHandoff: 'fallback',
      prfFallback: true,
    });
    expect(prfFallbackView.getByText(zh.vaults.protectedUnlock.browserPrfFallbackNote)).toBeTruthy();
  });

  it('VaultPasskeyChangeIntroView splits desktop (browserNote) vs fallback (browserFallbackNote / browserPrfFallbackNote) copy', () => {
    const i18n = makeI18n('zh');
    const desktopIntro = render(
      <I18nextProvider i18n={i18n}>
        <Dialog open onOpenChange={() => {}}>
          <VaultPasskeyChangeIntroView
            protectedCount={2}
            busy={false}
            error={null}
            browserHandoff
            passkeyHandoff="desktop"
            onOpenInBrowser={() => {}}
            onCancel={() => {}}
            onStart={() => {}}
          />
        </Dialog>
      </I18nextProvider>,
    );
    expect(desktopIntro.getByText(zh.vaults.settings.passkey.changeDialog.browserNote)).toBeTruthy();
    expect(desktopIntro.queryByText(zh.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeNull();
    desktopIntro.unmount();

    const fallbackIntro = render(
      <I18nextProvider i18n={i18n}>
        <Dialog open onOpenChange={() => {}}>
          <VaultPasskeyChangeIntroView
            protectedCount={2}
            busy={false}
            error={null}
            browserHandoff
            passkeyHandoff="fallback"
            onOpenInBrowser={() => {}}
            onCancel={() => {}}
            onStart={() => {}}
          />
        </Dialog>
      </I18nextProvider>,
    );
    expect(fallbackIntro.getByText(zh.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeTruthy();
    expect(fallbackIntro.queryByText(zh.vaults.settings.passkey.changeDialog.browserNote)).toBeNull();
    fallbackIntro.unmount();

    const prfIntro = render(
      <I18nextProvider i18n={i18n}>
        <Dialog open onOpenChange={() => {}}>
          <VaultPasskeyChangeIntroView
            protectedCount={2}
            busy={false}
            error={null}
            browserHandoff
            passkeyHandoff="fallback"
            prfFallback
            onOpenInBrowser={() => {}}
            onCancel={() => {}}
            onStart={() => {}}
          />
        </Dialog>
      </I18nextProvider>,
    );
    expect(prfIntro.getByText(zh.vaults.protectedUnlock.browserPrfFallbackNote)).toBeTruthy();
  });

  it('VaultPasskeyChangeVerifyView adapts title to mode (add vs replace) and omits step when step={null}', () => {
    const i18n = makeI18n('zh');
    const addView = render(
      <I18nextProvider i18n={i18n}>
        <Dialog open onOpenChange={() => {}}>
          <VaultPasskeyChangeVerifyView
            mode="add"
            step={null}
            busy={false}
            error={null}
            onCancel={() => {}}
            onVerify={() => {}}
          />
        </Dialog>
      </I18nextProvider>,
    );
    expect(addView.getAllByText(zh.vaults.settings.passkey.addSecond).length).toBeGreaterThan(0);
    expect(addView.queryByText(zh.vaults.settings.passkey.changeDialog.step2)).toBeNull();
    expect(addView.getByText(zh.vaults.settings.passkey.changeDialog.verifyFactStillActiveAdd)).toBeTruthy();
    expect(addView.queryByText(zh.vaults.settings.passkey.changeDialog.verifyFactStillActive)).toBeNull();
    expect(addView.getByRole('button', { name: zh.vaults.settings.passkey.changeDialog.verifyAction })).toBeTruthy();
    addView.unmount();

    const legacyView = render(
      <I18nextProvider i18n={i18n}>
        <Dialog open onOpenChange={() => {}}>
          <VaultPasskeyChangeVerifyView
            busy={false}
            error={null}
            onCancel={() => {}}
            onVerify={() => {}}
          />
        </Dialog>
      </I18nextProvider>,
    );
    expect(legacyView.getAllByText(zh.vaults.settings.passkey.changeDialog.title).length).toBeGreaterThan(0);
    expect(legacyView.getByText(zh.vaults.settings.passkey.changeDialog.step2)).toBeTruthy();
    expect(legacyView.getByText(zh.vaults.settings.passkey.changeDialog.verifyFactStillActive)).toBeTruthy();
  });
});
