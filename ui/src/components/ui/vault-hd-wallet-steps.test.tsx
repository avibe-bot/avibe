// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import en from '@/i18n/en.json';
import { HdAccountAddressList, HdBackupStep, HdImportFields } from './vault-hd-wallet-steps';

const copy = vi.hoisted(() => vi.fn<(text: string) => Promise<boolean>>());
vi.mock('@/lib/utils', async (original) => ({ ...await original<typeof import('@/lib/utils')>(), copyTextToClipboard: copy }));

const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
const hd = en.vaults.hd;
const WORDS = 'legal winner thank year wave sausage worth useful legal winner thank yellow'.split(' ');

afterEach(() => { cleanup(); copy.mockReset(); });

const shown = () => {
  render(<I18nextProvider i18n={i18n}><HdBackupStep words={WORDS} /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: hd.backup.show.replace('{{count}}', '12') }));
};

it('copies the backup through the shared clipboard helper (with its LAN-HTTP fallback)', async () => {
  copy.mockResolvedValue(true);
  shown();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: hd.backup.copy })); });
  expect(copy).toHaveBeenCalledExactlyOnceWith(WORDS.join(' '));
  expect(screen.getByRole('button', { name: hd.backup.copied })).toBeTruthy();
});

it('does not claim the words were copied when copying fails', async () => {
  copy.mockResolvedValue(false);
  shown();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: hd.backup.copy })); });
  expect(screen.queryByRole('button', { name: hd.backup.copied })).toBeNull();
});

it('shows the Taproot-only comparison hint only when Taproot is the sole offered BTC type', () => {
  const account = {
    eth: '0xE',
    btc_taproot: 'bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr',
    btc_segwit: 'bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu',
    btc_legacy: '1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA',
    solana: 'HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk',
  };
  const view = (types?: ('p2pkh' | 'p2wpkh' | 'p2tr')[]) => (
    <I18nextProvider i18n={i18n}><HdAccountAddressList account={account} types={types} /></I18nextProvider>
  );
  const { rerender } = render(view(['p2tr']));
  expect(screen.getByRole('button', { name: en.vaults.dialog.moreInfo })).toBeTruthy();
  rerender(view(['p2wpkh']));
  expect(screen.getByText(account.btc_segwit)).toBeTruthy();
  expect(screen.queryByRole('button', { name: en.vaults.dialog.moreInfo })).toBeNull();
  rerender(view(['p2pkh', 'p2wpkh', 'p2tr']));
  expect(screen.getByText(account.btc_segwit)).toBeTruthy();
  expect(screen.queryByRole('button', { name: en.vaults.dialog.moreInfo })).toBeNull();
});

it('shows SegWit first with the type chip and updated hint in the seed-import preview', () => {
  const preview = {
    account: 0,
    eth: '0x9858EfFD232B4033E47d90003D41EC34EcaEda94',
    btc_taproot: 'bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr',
    btc_segwit: 'bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu',
    btc_legacy: '1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA',
    solana: 'HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk',
    paths: { evm: "m/44'/60'/0'/0/0", bitcoin: "m/86'/0'/0'/0/0", solana: "m/44'/501'/0'/0'" },
  };
  render(
    <I18nextProvider i18n={i18n}>
      <HdImportFields
        text={WORDS.join(' ')}
        onTextChange={vi.fn()}
        check={{ ok: true, words: WORDS }}
        passphrase=""
        onPassphraseChange={vi.fn()}
        preview={preview}
      />
    </I18nextProvider>,
  );
  expect(screen.getByText(preview.btc_segwit)).toBeTruthy();
  expect(screen.queryByText(preview.btc_taproot)).toBeNull();
  expect(screen.getByRole('button', { name: en.vaults.addresses.btcTypeChoose.replace('{{type}}', en.vaults.addresses.typeSegwit) })).toBeTruthy();
  expect(screen.queryByRole('button', { name: en.vaults.dialog.moreInfo })).toBeNull();
  expect(screen.getByText(en.vaults.hd.import.previewHint)).toBeTruthy();
});
