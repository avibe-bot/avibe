/* @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import en from '@/i18n/en.json';
import { BtcAddressRow, KeyAddressList } from './btc-address-row';

afterEach(cleanup);
const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
const a = en.vaults.addresses;
const ADDR = {
  p2tr: 'bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr',
  p2wpkh: 'bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu',
  p2pkh: '1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA',
};
const wrap = (node: React.ReactNode) => render(<I18nextProvider i18n={i18n}>{node}</I18nextProvider>);
const chip = () => screen.getByRole('button', { name: new RegExp(`^${a.btcType}`) });

it('shows one BTC address, SegWit first, and switches among the types the server lists', async () => {
  wrap(<BtcAddressRow types={['p2pkh', 'p2wpkh', 'p2tr']} addresses={ADDR} />);
  expect(screen.getByText(ADDR.p2wpkh)).toBeTruthy();
  expect(screen.queryByText(ADDR.p2tr)).toBeNull();
  await act(async () => { fireEvent.click(chip()); });
  const options = screen.getAllByRole('radio');
  expect(options.map((o) => o.textContent)).toEqual([`${a.typeSegwit}${a.prefixSegwit}`, `${a.typeTaproot}${a.prefixTaproot}`, `${a.typeLegacy}${a.prefixLegacy}`]);
  await act(async () => { fireEvent.click(screen.getByRole('radio', { name: new RegExp(a.typeTaproot) })); });
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
  expect(screen.queryByText(ADDR.p2wpkh)).toBeNull();
  expect(screen.queryByRole('radio')).toBeNull();
  await act(async () => { fireEvent.click(chip()); });
  await act(async () => { fireEvent.click(screen.getByRole('radio', { name: new RegExp(a.typeLegacy) })); });
  expect(screen.getByText(ADDR.p2pkh)).toBeTruthy();
  expect(screen.queryByText(ADDR.p2tr)).toBeNull();
});

it('falls back to Taproot when SegWit is absent, and moves to SegWit once prepared unless the user already picked a type', async () => {
  const { rerender } = wrap(<BtcAddressRow types={['p2tr']} addresses={ADDR} />);
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
  rerender(<I18nextProvider i18n={i18n}><BtcAddressRow types={['p2pkh', 'p2wpkh', 'p2tr']} addresses={ADDR} /></I18nextProvider>);
  expect(screen.getByText(ADDR.p2wpkh)).toBeTruthy();
  await act(async () => { fireEvent.click(chip()); });
  await act(async () => { fireEvent.click(screen.getByRole('radio', { name: new RegExp(a.typeTaproot) })); });
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
  rerender(<I18nextProvider i18n={i18n}><BtcAddressRow types={['p2pkh', 'p2wpkh', 'p2tr']} addresses={ADDR} /></I18nextProvider>);
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
});

it('falls back to Taproot when p2wpkh is listed without a SegWit address', () => {
  wrap(<BtcAddressRow types={['p2pkh', 'p2wpkh', 'p2tr']} addresses={{ p2tr: ADDR.p2tr, p2pkh: ADDR.p2pkh }} />);
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
});

it('offers only the listed types, and draws no chip when there is one', () => {
  wrap(<BtcAddressRow types={['p2tr']} addresses={ADDR} />);
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
  expect(screen.queryByRole('button', { name: new RegExp(`^${a.btcType}`) })).toBeNull();
  expect(screen.queryByText(ADDR.p2wpkh)).toBeNull();
});

it('KeyAddressList defaults to SegWit when the server lists all three types', () => {
  wrap(<KeyAddressList types={['p2pkh', 'p2wpkh', 'p2tr']} addresses={{ eth: '0xE', btc_taproot: ADDR.p2tr, btc_segwit: ADDR.p2wpkh, btc_legacy: ADDR.p2pkh }} />);
  expect(screen.getByText(ADDR.p2wpkh)).toBeTruthy();
  expect(screen.queryByText(ADDR.p2tr)).toBeNull();
  expect(chip()).toBeTruthy();
});

it('without a type list from the server, a key shows only its Taproot address (never inferred types)', () => {
  wrap(<KeyAddressList addresses={{ eth: '0xE', btc_taproot: ADDR.p2tr, btc_segwit: ADDR.p2wpkh, btc_legacy: ADDR.p2pkh }} />);
  expect(screen.getByText(ADDR.p2tr)).toBeTruthy();
  expect(screen.queryByText(ADDR.p2wpkh)).toBeNull();
  expect(screen.queryByText(ADDR.p2pkh)).toBeNull();
  expect(screen.queryByRole('button', { name: new RegExp(`^${a.btcType}`) })).toBeNull();
});

it('a protected key the server lists as Taproot-only gets no switch even though other addresses exist', () => {
  wrap(<KeyAddressList types={['p2tr']} addresses={{ eth: '0xE', btc_taproot: ADDR.p2tr, btc_segwit: ADDR.p2wpkh, btc_legacy: ADDR.p2pkh }} />);
  expect(screen.queryByRole('button', { name: new RegExp(`^${a.btcType}`) })).toBeNull();
  expect(screen.queryByText(ADDR.p2wpkh)).toBeNull();
});

it('puts each copy button right after its address: the address box is sized to the address, not the row', () => {
  wrap(<KeyAddressList types={['p2tr']} addresses={{ eth: '0xE', btc_taproot: ADDR.p2tr }} />);
  for (const value of ['0xE', ADDR.p2tr]) {
    const box = screen.getByText(value);
    // It may shrink and truncate on a narrow row, but never grows to fill it.
    expect(box.className).toContain('truncate');
    expect(box.className).not.toMatch(/\bflex-1\b/);
    // The copy button is the next element after the address.
    expect(box.nextElementSibling?.getAttribute('aria-label')).toMatch(/Copy/);
  }
});
