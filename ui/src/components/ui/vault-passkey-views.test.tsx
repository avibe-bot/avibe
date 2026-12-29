// @vitest-environment jsdom

import { createInstance } from 'i18next';
import { cleanup, render, within } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyKeySummary, VaultPasskeyStatus } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { Dialog } from './dialog';
import { VaultPasskeySettingsView } from './vault-passkey-views';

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

function renderSettings(keys: VaultPasskeyKeySummary[], lng: 'en' | 'zh' = 'zh') {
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
});
