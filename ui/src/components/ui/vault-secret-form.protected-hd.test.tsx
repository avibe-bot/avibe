/* @vitest-environment jsdom */

// Protected seed-phrase wallets in the Add key dialog (contract rev0.7; ui/design:
// vault/mnemonic/protected/*). The page never handles words or a passphrase: the click opens the
// sandbox window, the opaque result is saved, and the wallet is offered only after the daemon's
// snapshot matches that result exactly. Once saving started, no failure is called "not saved".
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import type { ReactNode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import en from '@/i18n/en.json';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { VaultSandboxError } from '@/lib/vaultSandboxClient';
import { isHdWalletBlocked, pruneHdWalletBlocks, unblockHdWallet } from '@/lib/vaultHdQuarantine';

import { VaultSecretForm } from './vault-secret-form';

const wallet = JSON.parse(readFileSync(resolve(__dirname, '../../lib/__fixtures__/protected-hd-public-wallet.json'), 'utf8')) as {
  envelope: { ciphertext: string; nonce: string; wrap_meta: string };
  envelope_sha256: string;
  reordered_envelope_sha256: string;
  accounts: Array<Record<string, unknown>>;
  expected_account0: Record<string, string>;
};

const api = vi.hoisted(() => ({
  listDependencies: vi.fn(async () => ({ ok: true, deps: [{ id: 'avault', status: 'ready', version: '0.1.12' }] })),
  listVaultSecrets: vi.fn(async () => ({ secrets: [] })),
  listSkills: vi.fn(async () => ({ skills: [] })),
  createVaultSecret: vi.fn(),
  getVaultHdReconciliation: vi.fn(),
  getVaultPubkey: vi.fn(),
  connectWorkbenchEvents: vi.fn(() => vi.fn()),
}));
const vault = vi.hoisted(() => ({
  status: 'locked' as string,
  refresh: vi.fn(),
  afterCreated: vi.fn(),
  sealValue: vi.fn(),
  sealHdWallet: vi.fn(),
}));
const popup = vi.hoisted(() => ({ blocked: false, opened: 0, close: vi.fn() }));
vi.mock('@/context/ApiContext', async (original) => ({ ...await original<typeof import('@/context/ApiContext')>(), useApi: () => api }));
vi.mock('@/lib/useProtectedVault', () => ({ useProtectedVault: () => vault, useProtectedHdSupported: () => true, useVaultSandboxWarm: () => true }));
vi.mock('@/lib/vaultSandboxClient', async (original) => ({
  ...await original<typeof import('@/lib/vaultSandboxClient')>(),
  openVaultAuthorizationWindow: () => {
    popup.opened += 1;
    return popup.blocked ? null : { id: 'window-1', close: popup.close };
  },
}));
vi.mock('./vault-protected-unlock', () => ({ VaultProtectedUnlock: () => <div role="note">protected-unlock</div> }));

const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', fallbackLng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
const p = en.vaults.hd.protected;
const NAME = 'COLD_WALLET';
const fill = (template: string, values: Record<string, string>) => template.replace(/\{\{(\w+)\}\}/g, (_m, key: string) => values[key]);

const sealed = { envelope: wallet.envelope, accounts: wallet.accounts, expectedAccount0: wallet.expected_account0, establishingVmk: false };
const snapshot = (over: Record<string, unknown> = {}) => ({
  name: NAME,
  secret_id: 'vlt_public_1',
  kind: 'keypair',
  protection: 'protected',
  signer_kind: 'hd-seed',
  bitcoin_profile: 'bitcoin-address-types-v1',
  envelope_sha256: wallet.envelope_sha256,
  accounts: wallet.accounts,
  expected_account0: wallet.expected_account0,
  ...over,
});

const AsOwner = ({ children }: { children: ReactNode }) => (
  <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: OWNER_INSTANCE_CAPABILITIES }}>{children}</InstanceAuthorizationContext.Provider>
);

beforeEach(() => {
  vi.stubGlobal('isSecureContext', true);
  vault.status = 'locked';
  popup.blocked = false;
  popup.opened = 0;
  vault.sealHdWallet.mockResolvedValue(sealed);
});
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); unblockHdWallet(NAME); });

const openProtected = async (source: 'generate' | 'import' = 'generate') => {
  const onCreated = vi.fn();
  render(<I18nextProvider i18n={i18n}><AsOwner><VaultSecretForm onCancel={vi.fn()} onCreated={onCreated} /></AsOwner></I18nextProvider>);
  await waitFor(() => expect(api.listDependencies).toHaveBeenCalled());
  fireEvent.click(screen.getByRole('radio', { name: en.vaults.dialog.kindKeypair }));
  fireEvent.change(screen.getByRole('textbox', { name: `${en.vaults.dialog.name} ${en.vaults.dialog.nameHint}` }), { target: { value: NAME } });
  fireEvent.click(screen.getByRole('radio', { name: en.vaults.hd.chainMnemonic }));
  if (source === 'import') fireEvent.click(screen.getByRole('radio', { name: en.vaults.dialog.signingImport }));
  fireEvent.click(screen.getByRole('button', { name: new RegExp(`^${en.vaults.dialog.protectedProtection}`) }));
  return onCreated;
};
const launch = async (mode: 'create' | 'import' = 'create') => {
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: mode === 'create' ? p.launchCreate : p.launchImport })); });
};

it('takes nothing secret on the page: no word, passphrase or check fields, and no ask switch', async () => {
  await openProtected();
  expect(screen.queryByRole('textbox', { name: en.vaults.hd.import.label })).toBeNull();
  expect(screen.queryByText(en.vaults.hd.passphrase.title)).toBeNull();
  expect(screen.queryByRole('switch', { name: en.vaults.hd.askAccount0 })).toBeNull();
  expect(screen.getByText(p.tierNote)).toBeTruthy();
  expect(screen.getByText(p.generateHint)).toBeTruthy();
  // Why the words open in their own window, said before it opens (create and import).
  expect(screen.getByText(p.windowWhy)).toBeTruthy();
  fireEvent.click(screen.getByRole('radio', { name: en.vaults.dialog.signingImport }));
  expect(screen.getByText(p.windowWhy)).toBeTruthy();
});

it('when the window hands back, the dialog lands on the result: the notice takes focus', async () => {
  await openProtected();
  vault.sealHdWallet.mockRejectedValue(new VaultSandboxError('authorization_window_closed', 'x', true));
  await launch();
  const notice = screen.getByText(p.notice.closed);
  expect(notice.closest('[tabindex="-1"]')).toBe(document.activeElement);
});

it('moves focus only on the hand-back: not when saving goes on to checking, nor when the name check stops the launch', async () => {
  await openProtected();
  let answer: (value: unknown) => void = () => {};
  api.createVaultSecret.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
  await launch();
  // waiting → saving: handed back, the notice holds focus. Move focus elsewhere, then saving → checking.
  const outside = screen.getByRole('button', { name: en.vaults.dialog.cancel });
  outside.removeAttribute('disabled');
  outside.focus();
  api.getVaultHdReconciliation.mockReturnValue(new Promise(() => {}));
  await act(async () => { answer({ ok: false, code: 'something_new', message: 'x' }); });
  expect(document.activeElement).toBe(outside);
});

it('says why the window is separate only on Protected: a Standard wallet is made on this page', async () => {
  // A fresh tab: no tier remembered from the tests before.
  sessionStorage.clear();
  render(<I18nextProvider i18n={i18n}><AsOwner><VaultSecretForm onCancel={vi.fn()} onCreated={vi.fn()} /></AsOwner></I18nextProvider>);
  await waitFor(() => expect(api.listDependencies).toHaveBeenCalled());
  fireEvent.click(screen.getByRole('radio', { name: en.vaults.dialog.kindKeypair }));
  fireEvent.click(screen.getByRole('radio', { name: en.vaults.hd.chainMnemonic }));
  expect(screen.queryByText(p.windowWhy)).toBeNull();
  fireEvent.click(screen.getByRole('radio', { name: en.vaults.dialog.signingImport }));
  expect(screen.queryByText(p.windowWhy)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: new RegExp(`^${en.vaults.dialog.protectedProtection}`) }));
  expect(screen.getByText(p.windowWhy)).toBeTruthy();
});

it('creates: opens the window from the click, saves the opaque result, and offers it only after an exact match', async () => {
  const onCreated = await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: true, secret: {}, reconciliation: snapshot() });
  await launch();
  expect(popup.opened).toBe(1);
  expect(vault.sealHdWallet).toHaveBeenCalledWith(NAME, 'create', 'window-1');
  expect(popup.close).toHaveBeenCalled();
  expect(api.createVaultSecret).toHaveBeenCalledOnce();
  const payload = api.createVaultSecret.mock.calls[0][0] as Record<string, unknown>;
  expect(payload).toEqual({
    name: NAME, kind: 'keypair', signer_kind: 'hd-seed', protection: 'protected',
    sealed: wallet.envelope, accounts: wallet.accounts, expected_account0: wallet.expected_account0,
  });
  expect(await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeTruthy();
  expect(screen.getByText(p.done.recovery)).toBeTruthy();
  // The standard done screen: the same check line (protected wording), and how an Agent uses it.
  expect(screen.getByText(p.verified)).toBeTruthy();
  expect(screen.getByText(p.done.body)).toBeTruthy();
  expect(screen.getByText(en.vaults.hd.done.howTitle)).toBeTruthy();
  expect(screen.getByText(wallet.expected_account0.eth)).toBeTruthy();
  expect(vault.afterCreated).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: en.vaults.hd.done.finish }));
  expect(onCreated).toHaveBeenCalledWith(NAME, 'created');
});

it('imports with the same flow', async () => {
  await openProtected('import');
  api.createVaultSecret.mockResolvedValue({ ok: true, reconciliation: snapshot() });
  await launch('import');
  expect(vault.sealHdWallet).toHaveBeenCalledWith(NAME, 'import', 'window-1');
  expect(await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeTruthy();
});

it('sends the setup registration with the first protected secret', async () => {
  await openProtected();
  vault.sealHdWallet.mockResolvedValue({ ...sealed, establishingVmk: true, authzFactorRegistration: { challenge_id: 'c1', credential: { rawId: 'r', response: {} } } });
  api.createVaultSecret.mockResolvedValue({ ok: true, reconciliation: snapshot() });
  await launch();
  expect(api.createVaultSecret.mock.calls[0][0]).toEqual(expect.objectContaining({
    establishing_vmk: true, authz_factor_registration: { challenge_id: 'c1', credential: { rawId: 'r', response: {} } },
  }));
});

it.each([
  ['blocked', null, p.notice.blocked],
  ['cancelled', new VaultSandboxError('authorization_cancelled', 'x', true), p.notice.cancelled],
  ['closed', new VaultSandboxError('authorization_window_closed', 'x', true), p.notice.closed],
  ['timed out', new VaultSandboxError('authorization_window_timeout', 'x', true), p.notice.timeout],
  ['reset', new VaultSandboxError('sandbox_reset', 'x', true), p.notice.reset],
  ['wrong passkey', new VaultSandboxError('passkey_wrong_credential', 'x'), en.errors.passkey_wrong_credential],
  ['UV missing', new VaultSandboxError('passkey_uv_missing', 'x'), en.errors.passkey_uv_missing],
  ['PRF mismatch', new VaultSandboxError('passkey_prf_mismatch', 'x'), en.errors.passkey_prf_mismatch],
  ['refused', new VaultSandboxError('seal_hd_failed', 'boom'), p.notice.failed],
])('before anything is sent: %s says nothing was saved and can be tried again', async (_label, error, notice) => {
  await openProtected();
  if (error === null) popup.blocked = true;
  else vault.sealHdWallet.mockRejectedValue(error);
  await launch();
  expect(screen.getByText(notice)).toBeTruthy();
  expect(api.createVaultSecret).not.toHaveBeenCalled();
  expect(api.getVaultHdReconciliation).not.toHaveBeenCalled();
  expect((screen.getByRole('button', { name: p.launchCreate }) as HTMLButtonElement).disabled).toBe(false);
});

it.each([
  // The answer's own addresses are a decoy: only the window's confirmed #0 addresses are ever shown.
  ['all three types the save answer lists', { name: NAME, accounts: [{ account: 0, btc_segwit: 'bc1qDECOY', bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'] }] }, true],
  ['a save answer that lists Taproot only', { name: NAME, accounts: [{ account: 0, bitcoin_address_types: ['p2tr'] }] }, false],
  ['a list without Taproot', { name: NAME, accounts: [{ account: 0, bitcoin_address_types: ['p2wpkh'] }] }, false],
  ['a save answer with no list', {}, false],
  ['a list for another name', { name: 'OTHER', accounts: [{ account: 0, bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'] }] }, false],
])('the done screen offers BTC as the server lists it: %s', async (_label, secret, switchable) => {
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: true, secret, reconciliation: snapshot() });
  await launch();
  await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }));
  const chip = screen.queryByRole('button', { name: fill(en.vaults.addresses.btcTypeChoose, { type: en.vaults.addresses.typeSegwit }) });
  expect(Boolean(chip)).toBe(switchable);
  if (!chip) {
    expect(screen.getByText(wallet.expected_account0.btc_taproot)).toBeTruthy();
    return;
  }
  // SegWit is shown first using the window's confirmed #0 address, never the decoy from the save answer.
  expect(screen.getByText(wallet.expected_account0.btc_segwit)).toBeTruthy();
  expect(screen.queryByText('bc1qDECOY')).toBeNull();
  // Switching to Taproot also shows the window's confirmed #0 address.
  fireEvent.click(chip);
  fireEvent.click(await screen.findByRole('radio', { name: new RegExp(`^${en.vaults.addresses.typeTaproot}`) }));
  expect(await screen.findByText(wallet.expected_account0.btc_taproot)).toBeTruthy();
});

it('a lost save reply is checked, never retried: unconfirmed until the exact wallet is found by name', async () => {
  await openProtected();
  api.createVaultSecret.mockRejectedValue(new TypeError('Failed to fetch'));
  api.getVaultHdReconciliation.mockRejectedValueOnce(new TypeError('Failed to fetch'));
  await launch();
  const unconfirmed = fill(p.notice.unconfirmed, { name: NAME });
  expect(await screen.findByText(unconfirmed)).toBeTruthy();
  expect(screen.queryByText(/nothing was saved/i)).toBeNull();
  expect(screen.queryByRole('button', { name: p.launchCreate })).toBeNull();
  // Check again: the wallet that was saved is exactly this one, so it is offered.
  api.getVaultHdReconciliation.mockResolvedValueOnce({ ok: true, reconciliation: snapshot() });
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: p.checkAgain })); });
  expect(await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeTruthy();
  expect(api.createVaultSecret).toHaveBeenCalledOnce();
  expect(vault.sealHdWallet).toHaveBeenCalledOnce();
});

it('an import refused for its name, where the same words may already be saved: unconfirmed, never "not saved"', async () => {
  await openProtected('import');
  api.createVaultSecret.mockResolvedValue({ ok: false, code: 'secret_exists', message: 'raw server text' });
  // An earlier import of these words holds the name (same addresses, another envelope): it may be
  // this wallet, so nothing is offered and nothing is called unsaved.
  api.getVaultHdReconciliation.mockResolvedValue({ ok: true, reconciliation: snapshot({ secret_id: 'vlt_other', envelope_sha256: wallet.reordered_envelope_sha256 }) });
  await launch('import');
  expect(await screen.findByText(fill(p.notice.unconfirmed, { name: NAME }))).toBeTruthy();
  // A known refusal reads in the UI's language (en here), not as the server's raw text.
  expect(screen.getByText(fill(p.notice.refusal, { message: p.refusals.secret_exists }))).toBeTruthy();
  expect(screen.queryByText(/nothing was saved/i)).toBeNull();
  expect(screen.queryByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeNull();
  expect(vault.sealHdWallet).toHaveBeenCalledOnce();
});

it('a saved wallet that differs from the window result is not offered', async () => {
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: true, reconciliation: snapshot({ envelope_sha256: wallet.reordered_envelope_sha256 }) });
  await launch();
  expect(await screen.findByText(fill(p.notice.mismatch, { name: NAME }))).toBeTruthy();
  expect(screen.queryByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeNull();
  expect(screen.queryByRole('button', { name: p.checkAgain })).toBeNull();
});

it('an unreadable save answer is checked by name, and only a complete match is offered', async () => {
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: true, reconciliation: { ...snapshot(), extra: true } });
  // First read: one row differs (not this wallet); second read: exactly this wallet.
  api.getVaultHdReconciliation
    .mockResolvedValueOnce({ ok: true, reconciliation: snapshot({ accounts: wallet.accounts.map((row, i) => (i === 19 ? { ...row, solana: '00'.repeat(32) } : row)) }) })
    .mockResolvedValueOnce({ ok: true, reconciliation: snapshot() });
  await launch();
  expect(await screen.findByText(fill(p.notice.unconfirmed, { name: NAME }))).toBeTruthy();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: p.checkAgain })); });
  expect(await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeTruthy();
});

it('shows the vault setup first when there is no protected vault yet', async () => {
  vault.status = 'needs-setup';
  await openProtected();
  expect(screen.getByText('protected-unlock')).toBeTruthy();
  expect((screen.getByRole('button', { name: p.launchCreate }) as HTMLButtonElement).disabled).toBe(true);
});

it('closing the dialog while the window is open closes the window, and a late result is never saved', async () => {
  let finish: (value: typeof sealed) => void = () => undefined;
  vault.sealHdWallet.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  await openProtected();
  await launch();
  expect(screen.getByText(p.notice.waiting)).toBeTruthy();
  cleanup();
  expect(popup.close).toHaveBeenCalled();
  await act(async () => { finish(sealed); });
  expect(api.createVaultSecret).not.toHaveBeenCalled();
});

it('keeps an unconfirmed or mismatched wallet blocked outside the dialog, but not a name another record holds', async () => {
  // Lost answer: whatever is under the name may be unconfirmed, so it stays blocked from funding.
  await openProtected();
  api.createVaultSecret.mockRejectedValue(new TypeError('Failed to fetch'));
  api.getVaultHdReconciliation.mockRejectedValue(new TypeError('Failed to fetch'));
  await launch();
  await screen.findByText(fill(p.notice.unconfirmed, { name: NAME }));
  expect(isHdWalletBlocked(NAME)).toBe(true);
  // A later exact match lifts it.
  api.getVaultHdReconciliation.mockResolvedValueOnce({ ok: true, reconciliation: snapshot() });
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: p.checkAgain })); });
  await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }));
  expect(isHdWalletBlocked(NAME)).toBe(false);
  cleanup();

  // The saved record differs from the window's result: blocked, never deleted.
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: true, reconciliation: snapshot({ envelope_sha256: wallet.reordered_envelope_sha256 }) });
  await launch();
  await screen.findByText(fill(p.notice.mismatch, { name: NAME }));
  expect(isHdWalletBlocked(NAME)).toBe(true);
  unblockHdWallet(NAME);
  cleanup();

  // Refused because the name is taken: that other record is not this browser's to block.
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: false, code: 'secret_exists', message: 'exists' });
  api.getVaultHdReconciliation.mockResolvedValue({ ok: false, code: 'invalid_hd_wallet' });
  await launch();
  await screen.findByText(p.nameTakenCreate);
  expect(isHdWalletBlocked(NAME)).toBe(false);
});

it('an id named in an unreadable save answer is held: a same-name copy under another id is not confirmed', async () => {
  await openProtected();
  // The save answer names vlt_public_1 but carries an extra field; the read finds a full copy under vlt_copy.
  api.createVaultSecret.mockResolvedValue({ ok: true, reconciliation: { ...snapshot(), extra: true } });
  api.getVaultHdReconciliation
    .mockResolvedValueOnce({ ok: true, reconciliation: snapshot({ secret_id: 'vlt_copy' }) })
    .mockResolvedValueOnce({ ok: true, reconciliation: snapshot() });
  await launch();
  expect(await screen.findByText(fill(p.notice.unconfirmed, { name: NAME }))).toBeTruthy();
  expect(screen.queryByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeNull();
  // The record it named, complete and matching: confirmed.
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: p.checkAgain })); });
  expect(await screen.findByText(fill(en.vaults.hd.done.title, { name: NAME }))).toBeTruthy();
});

it('an unknown refusal is shown in Avibe’s own words', async () => {
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: false, code: 'something_new', message: 'Something new went wrong' });
  api.getVaultHdReconciliation.mockResolvedValue({ ok: false, code: 'secret_not_found' });
  await launch();
  expect(await screen.findByText(fill(p.notice.refusal, { message: 'Something new went wrong' }))).toBeTruthy();
});

it('blocks the wallet from before the save leaves, so a dialog closed mid-save never shows it', async () => {
  let answer: (value: unknown) => void = () => undefined;
  api.createVaultSecret.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
  await openProtected();
  await launch();
  expect(screen.getByText(p.notice.saving)).toBeTruthy();
  expect(isHdWalletBlocked(NAME)).toBe(true);
  // The list refreshes while the save is pending and does not show the wallet yet: still blocked.
  pruneHdWalletBlocks([], Date.now() + 60_000);
  expect(isHdWalletBlocked(NAME)).toBe(true);
  cleanup();
  // The dialog is gone; the answer arrives later and matches: the block lifts.
  await act(async () => { answer({ ok: true, reconciliation: snapshot() }); });
  expect(isHdWalletBlocked(NAME)).toBe(false);
});

it('an empty or unreadable save answer is not a refusal: the wallet stays blocked while it is checked', async () => {
  await openProtected();
  // What the API wrapper hands back for an empty or non-JSON body.
  api.createVaultSecret.mockResolvedValue({});
  let read: (value: unknown) => void = () => undefined;
  api.getVaultHdReconciliation.mockImplementation(() => new Promise((resolve) => { read = resolve; }));
  await launch();
  expect(screen.getByText(fill(p.notice.checking, { name: NAME }))).toBeTruthy();
  expect(isHdWalletBlocked(NAME)).toBe(true);
  await act(async () => { read({ ok: false, code: 'secret_not_found' }); });
  expect(isHdWalletBlocked(NAME)).toBe(true);
  // An ambiguous establishment answer is not definite either.
  cleanup();
  unblockHdWallet(NAME);
  await openProtected();
  api.createVaultSecret.mockResolvedValue({ ok: false, code: 'vault_already_initialized', message: 'x' });
  api.getVaultHdReconciliation.mockResolvedValue({ ok: false, code: 'secret_not_found' });
  await launch();
  await screen.findByText(fill(p.notice.unconfirmed, { name: NAME }));
  expect(isHdWalletBlocked(NAME)).toBe(true);
});

it('after a lost answer and a failed check, the block stays pending through list pruning', async () => {
  await openProtected();
  api.createVaultSecret.mockRejectedValue(new TypeError('Failed to fetch'));
  api.getVaultHdReconciliation.mockResolvedValue({ ok: false, code: 'secret_not_found' });
  await launch();
  await screen.findByText(fill(p.notice.unconfirmed, { name: NAME }));
  // The server may still be committing: a later list that does not show the wallet yet keeps the block.
  pruneHdWalletBlocks([], Date.now() + 60_000);
  expect(isHdWalletBlocked(NAME)).toBe(true);
});
