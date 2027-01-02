// @vitest-environment jsdom

import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, act, within } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VaultGrantDuration, VaultRequest } from '@/context/ApiContext';
import type { BlindBox } from '@/lib/vaultCrypto';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { resetVaultSandboxClient } from '@/lib/vaultSandboxClient';
import { stubReleaseFetch } from '@/lib/__fixtures__/vaultSandboxTransport';
import { VaultApprovalCard } from './vault-approval-card';

const api = vi.hoisted(() => ({
  createVaultAgentBindingsBatch: vi.fn(),
  fulfillVaultAccessRequest: vi.fn(),
  getVaultSettings: vi.fn(),
  saveVaultSettings: vi.fn(),
  denyVaultRequest: vi.fn(),
  approveVaultDeleteRequest: vi.fn(),
  listVaultSecrets: vi.fn(),
  signVaultDigest: vi.fn(),
  getSession: vi.fn(async () => ({ title: '' })),
  getAvaultAuthorization: vi.fn(),
  authorizeAvault: vi.fn(),
}));
const useVaultSandboxWarm = vi.hoisted(() => vi.fn((_enabled: boolean) => true));
const authorization = vi.hoisted(() => ({ capabilities: { can_use_vault_secrets: true, can_manage_instance: true } }));
const vault = vi.hoisted(() => ({
  status: 'locked',
  refresh: vi.fn(),
  approveProtectedRelease: vi.fn(),
  signProtectedRequest: vi.fn(),
}));

vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authorization,
}));
vi.mock('@/lib/useProtectedVault', () => ({ useProtectedVault: () => vault, useVaultSandboxWarm }));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const envelope = { ciphertext: 'c2VhbGVk', nonce: 'bm9uY2U=', wrap_meta: '{}' };
const protectedAccess = {
  requester: {},
  status: 'pending',
  message_id: null,
  created_at: '2026-10-01T00:00:00Z',
  decided_at: null,
  expires_at: null,
  id: 'vrq_access',
  request_type: 'access',
  secret_name: 'PROTON_BRIDGE_SMTP_PASSWORD',
  delivery: {},
  card: {
    request_type: 'access',
    protection: 'protected',
    secret_names: ['PROTON_BRIDGE_SMTP_PASSWORD'],
    protected_secret_names: ['PROTON_BRIDGE_SMTP_PASSWORD'],
    grant_options: [
      { grant_id: 'grant_1', unlock_material: [{ name: 'PROTON_BRIDGE_SMTP_PASSWORD', kind: 'static', envelope }] },
    ],
  },
} satisfies VaultRequest;

const standardSignRequest = {
  ...protectedAccess,
  id: 'vrq_sign',
  request_type: 'sign',
  secret_name: 'ETH_KEY',
  delivery: { digest: '00'.repeat(32), scheme: 'ecdsa-secp256k1-recoverable' },
  card: { request_type: 'sign', secret_name: 'ETH_KEY', kind: 'keypair', protection: 'standard' },
} satisfies VaultRequest;

// A 150-byte Solana transfer message, the public fixture shared with the sandbox, and its signer's address.
const solanaMessage =
  '01000103d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c'
  + '00000000000000000000000000000000000000000000000000000000000000000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20'
  + '01020200010c0200000040420f0000000000';
const solanaAddress = 'FVen3X669xLzsi6N2V91DoiyzHzg1uAgqiT8jZ9nS96Z';
const solanaSignRequest = {
  ...protectedAccess,
  id: 'vrq_solana',
  request_type: 'sign',
  secret_name: 'SOLANA_KEY',
  delivery: { message_hex: solanaMessage, scheme: 'ed25519' },
  card: { request_type: 'sign', secret_name: 'SOLANA_KEY', kind: 'keypair', protection: 'standard' },
} satisfies VaultRequest;

const deleteRequest = {
  ...protectedAccess,
  id: 'vrq_delete',
  request_type: 'delete',
  secret_name: 'OLD_TOKEN',
  delivery: { reason: 'rotated' },
  card: {
    card_type: 'approval',
    request_type: 'delete',
    secret_name: 'OLD_TOKEN',
    kind: 'static',
    protection: 'standard',
    default_field: 'value',
    fields: ['value'],
    description: 'Old credential',
    tags: ['prod'],
    session_id: 'ses_delete',
    reason: 'rotated',
  },
} satisfies VaultRequest;

const protectedDeleteRequest = {
  ...deleteRequest,
  card: { ...deleteRequest.card, protection: 'protected' },
} satisfies VaultRequest;

// The batch endpoint's reply for one issue; each issue carries its own approval nonce.
const issuedFor = (grantDuration: VaultGrantDuration) => ({
  ok: true,
  request_id: 'vrq_access',
  grant_id: 'grant_1',
  grant_duration: grantDuration,
  agent_pubkey: { public_key: 'agent-pk', fingerprint: 'agent-fp' },
  items: [
    {
      name: 'PROTON_BRIDGE_SMTP_PASSWORD',
      context: { issuedFor: grantDuration },
      approval: { nonce: `nonce-${grantDuration}`, expires_at_unix: 1 },
    },
  ],
});
const blindBox = { scheme: 'hpke-x25519-hkdfsha256-aes256gcm-v1', enc: 'enc', ct: 'ct' } as unknown as BlindBox;

beforeEach(async () => {
  await i18n.changeLanguage('en');
  stubReleaseFetch();
  // Only the card's refresh interval is faked, so promises and Testing Library keep real timers.
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  authorization.capabilities.can_use_vault_secrets = true;
  authorization.capabilities.can_manage_instance = true;
  api.getVaultSettings.mockResolvedValue({ ok: true, settings: { last_grant_ttl: 300 } });
  api.saveVaultSettings.mockResolvedValue({ ok: true });
  api.denyVaultRequest.mockResolvedValue({ ok: true });
  api.fulfillVaultAccessRequest.mockResolvedValue({ ok: true });
  api.approveVaultDeleteRequest.mockResolvedValue({ ok: true, removed: true, name: 'OLD_TOKEN' });
  api.createVaultAgentBindingsBatch.mockImplementation(async ({ grant_duration }: { grant_duration: VaultGrantDuration }) =>
    issuedFor(grant_duration),
  );
});

afterEach(() => {
  resetVaultSandboxClient();
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const card = () => (
  <I18nextProvider i18n={i18n}>
    <VaultApprovalCard request={protectedAccess} onResolved={vi.fn()} onCancel={vi.fn()} />
  </I18nextProvider>
);

const openWindow = () => {
  const popup = { closed: false, location: { replace: vi.fn() }, close: vi.fn(() => { popup.closed = true; }) };
  const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
  return { popup, open };
};

const approveButton = () => screen.getByRole('button', { name: /^approve$/i }) as HTMLButtonElement;
const approveWhenReady = async () => {
  await vi.waitFor(() => expect(approveButton().disabled).toBe(false));
  fireEvent.click(approveButton());
};

// Contract: the approval click of a protected access request opens the sandbox authorization
// window and hands the sandbox binding contexts issued while the card was open, for the duration
// being approved, without a daemon request after the window opens, and the card stops issuing while
// the sandbox releases them. A Home Screen app on iOS is frozen about two seconds after it opens a
// window, so a daemon round trip after the click (the regression) often leaves that window on its
// placeholder, and a refresh during the release supersedes the contexts it is releasing. The
// VaultsPage reveal tests cover only the reveal context, not these binding contexts.
describe('VaultApprovalCard defensive entry rejection', () => {
  it.each(['en', 'zh'] as const)('localizes a synchronous preopen failure in %s without fulfilling access', async (language) => {
    await i18n.changeLanguage(language);
    const copy = language === 'zh' ? zh : en;
    render(card());
    const approve = screen.getByRole('button', { name: copy.vaults.approval.approve }) as HTMLButtonElement;
    await vi.waitFor(() => expect(approve.disabled).toBe(false));
    vi.stubGlobal('isSecureContext', false);
    const { open } = openWindow();
    fireEvent.click(approve);
    expect(await screen.findByText(copy.errors.sandbox_browser_unavailable)).toBeTruthy();
    expect(open).not.toHaveBeenCalled();
    expect(api.fulfillVaultAccessRequest).not.toHaveBeenCalled();
  });
});

describe('VaultApprovalCard signing-address contract', () => {
  // An address is a statement about which public key authorizes the signature,
  // not just a list of every address derivable from the same secret.
  it.each([
    ['standard', 'schnorr-secp256k1-bip341-keypath', ['taproot']],
    ['standard', 'schnorr-secp256k1-bip340', []],
    ['standard', 'ecdsa-secp256k1-der', ['segwit', 'legacy']],
    ['protected', 'schnorr-secp256k1-bip340', []],
    ['protected', 'schnorr-secp256k1-bip341-keypath', []],
    ['protected', 'ecdsa-secp256k1-der', []],
    ['protected', 'ecdsa-secp256k1-recoverable', ['ethereum']],
  ] as const)('shows only truthful addresses for %s %s', async (protection, scheme, visible) => {
    const addresses = {
      btc_taproot: 'taproot', btc_segwit: 'segwit', btc_legacy: 'legacy', eth: 'ethereum',
    };
    api.listVaultSecrets.mockResolvedValue({ secrets: [{ name: 'ETH_KEY', signing_addresses: addresses }] });
    const request: VaultRequest = {
      ...standardSignRequest,
      delivery: { ...standardSignRequest.delivery, scheme },
      card: { ...standardSignRequest.card, protection },
    };
    await act(async () => {
      render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    });
    expect(api.listVaultSecrets).toHaveBeenCalled();
    for (const address of Object.values(addresses)) {
      expect(screen.queryByText(address) !== null).toBe(visible.some((value) => value === address));
    }
    // The key's custody is said once, in the bottom note, and only on a protected card.
    expect(screen.queryByText(en.vaults.approval.signNote) !== null).toBe(protection === 'protected');
  });
});

// The sandbox signs a protected request against the daemon-signed operation context, and the
// daemon then settles it. An exact-message (Ed25519) completion is checked against the context the
// request stored, so dropping it from the completion makes every protected Solana signature fail.
// Each protected sign card says once where its key stays: the bottom note, in the browser and in the
// desktop app, which adds that the approval is finished in the browser.
describe('VaultApprovalCard protected custody note', () => {
  const protectedSign = {
    ...standardSignRequest,
    card: { ...standardSignRequest.card, protection: 'protected', secret_unlock_material: { name: 'ETH_KEY', kind: 'keypair', envelope } },
  } as unknown as VaultRequest;
  afterEach(() => { delete (window as { __AVIBE_DESKTOP_SHELL__?: true }).__AVIBE_DESKTOP_SHELL__; });

  it.each([
    ['in the browser', false],
    ['in the desktop app', true],
  ])('says it once %s', async (_label, desktop) => {
    if (desktop) Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });
    await act(async () => {
      render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={protectedSign} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    });
    expect(screen.getAllByText(en.vaults.approval.signNote)).toHaveLength(1);
    expect(Boolean(screen.queryByText(en.vaults.approval.browserNote))).toBe(desktop);
  });

  // "After Sign you see the content" is untrue where the button hands over to the browser.
  it.each([false, true])('speaks of the secure window only where it opens next (desktop: %s)', async (desktop) => {
    if (desktop) Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });
    const request = { ...protectedSign, delivery: { ...protectedSign.delivery, signing_context: { kind: 'arbitrary-content-v1', contentHex: '6869', hashAlgorithm: 'sha256', digest: '00'.repeat(32) } } } as unknown as VaultRequest;
    await act(async () => {
      render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    });
    expect(screen.getByText('2 bytes')).toBeTruthy();
    expect(Boolean(screen.queryByText(en.vaults.approval.contentReviewInWindow))).toBe(!desktop);
  });
});

describe('VaultApprovalCard protected signing completion', () => {
  const operationContext = { v: 2, purpose: 'sign', requestId: 'vrq_protected_sign' };
  const material = { name: 'SIGNING_KEY', kind: 'keypair', envelope };
  const protectedSign = (delivery: Record<string, unknown>): VaultRequest => ({
    ...protectedAccess,
    id: 'vrq_protected_sign',
    request_type: 'sign',
    secret_name: 'SIGNING_KEY',
    delivery: { ...delivery, operation_context: operationContext },
    card: { request_type: 'sign', secret_name: 'SIGNING_KEY', kind: 'keypair', protection: 'protected', secret_unlock_material: material },
  });
  const solanaContext = { kind: 'solana-transaction-v1', messageHex: solanaMessage };
  const evmContext = { kind: 'evm-transaction', chainId: '1', unsignedTransaction: {}, digestAlgorithm: 'keccak256', digest: '00'.repeat(32) };

  it.each([
    {
      label: 'an Ed25519 message, with its exact signing context',
      delivery: { scheme: 'ed25519', message_hex: solanaMessage, signing_context: solanaContext },
      result: { scheme: 'ed25519', signature: 'ab'.repeat(64), recovery_id: null },
      completion: { message_hex: solanaMessage, scheme: 'ed25519', signature: { signature: 'ab'.repeat(64) }, signing_context: solanaContext },
    },
    {
      label: 'a secp256k1 digest, unchanged',
      delivery: { scheme: 'ecdsa-secp256k1-recoverable', digest: '00'.repeat(32), signing_context: evmContext },
      result: { scheme: 'ecdsa-secp256k1-recoverable', signature: 'cd'.repeat(64), recovery_id: 1 },
      completion: { digest: '00'.repeat(32), scheme: 'ecdsa-secp256k1-recoverable', signature: { signature: 'cd'.repeat(64), recovery_id: 1 } },
    },
    ...[
      { kind: 'arbitrary-content-v1', contentHex: '6869', hashAlgorithm: 'sha256', digest: '00'.repeat(32) },
      { kind: 'raw-digest-v1', digest: '00'.repeat(32) },
    ].map((context) => ({
      label: `${context.kind}, with the context it was asked with`,
      delivery: { scheme: 'ecdsa-secp256k1-der', digest: '00'.repeat(32), signing_context: context },
      result: { scheme: 'ecdsa-secp256k1-der', signature: 'cd'.repeat(70), recovery_id: null },
      completion: { digest: '00'.repeat(32), scheme: 'ecdsa-secp256k1-der', signature: { signature: 'cd'.repeat(70) }, signing_context: context },
    })),
  ])('settles $label', async ({ delivery, result, completion }) => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    api.signVaultDigest.mockResolvedValue({ ok: true });
    vault.signProtectedRequest.mockResolvedValue(result);
    const { open } = openWindow();
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={protectedSign(delivery)} onResolved={onResolved} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    const sign = screen.getByRole('button', { name: en.vaults.approval.sign }) as HTMLButtonElement;
    await vi.waitFor(() => expect(sign.disabled).toBe(false));
    fireEvent.click(sign);

    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'sign' }));
    expect(open).toHaveBeenCalledOnce();
    const [sentMaterial, sentContext, scheme, sentOperation, windowId] = vault.signProtectedRequest.mock.calls[0];
    expect(sentMaterial).toEqual(material);
    expect(sentContext).toEqual(delivery.signing_context);
    expect(scheme).toBe(delivery.scheme);
    expect(sentOperation).toEqual(operationContext);
    expect(windowId).toMatch(/^[a-f0-9]{32}$/);
    expect(api.signVaultDigest).toHaveBeenCalledExactlyOnceWith({ name: 'SIGNING_KEY', request_id: 'vrq_protected_sign', ...completion });
  });
});

// The secure code did not finish downloading: the card says the network was too slow and offers a
// Retry that runs the same step again; a real mismatch keeps the tamper warning and no Retry.
describe('VaultApprovalCard secure code that did not load', () => {
  const evmContext = { kind: 'evm-transaction', chainId: '1', unsignedTransaction: {}, digestAlgorithm: 'keccak256', digest: '00'.repeat(32) };
  const request = {
    ...protectedAccess, id: 'vrq_slow', request_type: 'sign', secret_name: 'SIGNING_KEY',
    delivery: { scheme: 'ecdsa-secp256k1-recoverable', digest: '00'.repeat(32), signing_context: evmContext, operation_context: { v: 2, purpose: 'sign', requestId: 'vrq_slow' } },
    card: { request_type: 'sign', secret_name: 'SIGNING_KEY', kind: 'keypair', protection: 'protected', secret_unlock_material: { name: 'SIGNING_KEY', kind: 'keypair', envelope } },
  } as unknown as VaultRequest;
  const fail = (code: string) => Object.assign(new Error(code), { code });
  const start = async () => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    api.signVaultDigest.mockResolvedValue({ ok: true });
    openWindow();
    const onResolved = vi.fn();
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={onResolved} onCancel={vi.fn()} /></I18nextProvider>);
    const sign = screen.getByRole('button', { name: en.vaults.approval.sign }) as HTMLButtonElement;
    await vi.waitFor(() => expect(sign.disabled).toBe(false));
    fireEvent.click(sign);
    return onResolved;
  };

  it.each([
    ['the network was too slow', 'sandbox_unreachable', en.errors.sandbox_unreachable],
    // An offline device is told so, not that its network is slow (3.2.8).
    ['the device is offline', 'sandbox_offline', en.errors.sandbox_offline],
  ])('says %s and retries the same step in place', async (_label, code, copy) => {
    vault.signProtectedRequest
      .mockRejectedValueOnce(fail(code))
      .mockResolvedValueOnce({ scheme: 'ecdsa-secp256k1-recoverable', signature: 'cd'.repeat(64), recovery_id: 1 });
    const onResolved = await start();
    expect(await screen.findByText(copy)).toBeTruthy();
    expect(screen.queryByText(en.errors.sandbox_integrity_failed)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.requests.retry }));
    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'sign' }));
    expect(vault.signProtectedRequest).toHaveBeenCalledTimes(2);
  });

  it('keeps the tamper warning, with no Retry, for a real mismatch', async () => {
    vault.signProtectedRequest.mockRejectedValueOnce(fail('sandbox_integrity_failed'));
    await start();
    expect(await screen.findByText(en.errors.sandbox_integrity_failed)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.requests.retry })).toBeNull();
  });
});

// A protected seed-phrase wallet account (contract rev0.7 §5): the sandbox signs with the account
// the signed release names, which must be the persisted one; the completion repeats it exactly.
// A protected Bitcoin request names its input from the persisted, daemon-validated context: the type
// it spends and the requester's network label, and that the amounts are reviewed in the secure window.
// Nothing decoded from the transaction itself is shown here.
describe('VaultApprovalCard protected Bitcoin input row', () => {
  const a = en.vaults.approval;
  const fill = (template: string, values: Record<string, string>) => template.replace(/\{\{(\w+)\}\}/g, (_m, key: string) => values[key]);
  const btcSign = (context: unknown, protection: 'protected' | 'standard' = 'protected'): VaultRequest => ({
    ...protectedAccess,
    id: 'vrq_btc_input',
    request_type: 'sign',
    secret_name: 'BTC_KEY',
    delivery: { digest: '11'.repeat(32), scheme: 'ecdsa-secp256k1-der', ...(context === undefined ? {} : { signing_context: context }) },
    card: { request_type: 'sign', secret_name: 'BTC_KEY', kind: 'keypair', protection },
  } as unknown as VaultRequest);
  const show = (request: VaultRequest) => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
  };
  const legacy = { kind: 'bitcoin-p2pkh-v1', addressType: 'p2pkh', network: 'testnet', unsignedTransaction: '02', prevout: {}, sighashType: 1, digestAlgorithm: 'bitcoin-legacy-sighash-all', digest: '11'.repeat(32) };
  const segwit = { ...legacy, kind: 'bitcoin-p2wpkh-v1', addressType: 'p2wpkh', network: 'bitcoin', digestAlgorithm: 'bitcoin-bip143-sighash-all' };
  const taproot = { kind: 'bitcoin-taproot-keypath-v1', network: 'signet', unsignedTransaction: '02', prevout: {}, digestAlgorithm: 'bip341-sighash-default-keypath', digest: '11'.repeat(32) };

  it.each([
    ['Legacy', legacy, `${en.vaults.addresses.typeLegacy} P2PKH`, 'testnet'],
    ['SegWit', segwit, `${en.vaults.addresses.typeSegwit} P2WPKH`, 'bitcoin'],
    ['Taproot', taproot, en.vaults.addresses.typeTaproot, 'signet'],
  ])('names a %s input, the requester\'s network label, and where the amounts are checked', (_label, context, type, network) => {
    show(btcSign(context));
    expect(screen.getByText(a.btcInput)).toBeTruthy();
    expect(screen.getByText(type)).toBeTruthy();
    expect(screen.getByText(fill(a.btcInputNetwork, { network }))).toBeTruthy();
    expect(screen.getByText(a.btcInputReview)).toBeTruthy();
  });

  it.each([
    ['no context', undefined],
    ['a type that disagrees with its kind', { ...legacy, addressType: 'p2wpkh' }],
    ['an unknown network', { ...segwit, network: 'mainnet' }],
    ['an unknown kind', { ...segwit, kind: 'bitcoin-p2sh-v1' }],
    ['a Taproot context that names a type', { ...taproot, addressType: 'p2tr' }],
    ['a context that is not an object', 'bitcoin-p2pkh-v1'],
  ])('shows nothing for %s', (_label, context) => {
    show(btcSign(context));
    expect(screen.queryByText(a.btcInput)).toBeNull();
    expect(screen.queryByText(a.btcInputReview)).toBeNull();
  });

  it('says nothing more for a standard request, whose context is never decoded', () => {
    show(btcSign(segwit, 'standard'));
    expect(screen.queryByText(a.btcInput)).toBeNull();
  });
});

describe('VaultApprovalCard protected wallet account signing', () => {
  const material = { name: 'COLD_WALLET', kind: 'keypair', envelope };
  const derivation = { chain: 'bitcoin', account: 1, address_type: 'p2tr' };
  const btcContext = { kind: 'bitcoin-taproot-keypath-v1', network: 'bitcoin', digest: '11'.repeat(32) };
  const walletSign = (released: unknown, over: { delivery?: Record<string, unknown>; account?: Record<string, unknown> } = {}): VaultRequest => ({
    ...protectedAccess,
    id: 'vrq_wallet_sign',
    request_type: 'sign',
    secret_name: 'COLD_WALLET',
    delivery: {
      scheme: 'schnorr-secp256k1-bip341-keypath', digest: '11'.repeat(32), signing_context: btcContext, derivation,
      ...over.delivery,
      operation_context: { v: 2, purpose: 'sign', requestId: 'vrq_wallet_sign', release: { name: 'COLD_WALLET', derivation: released } },
    },
    card: {
      request_type: 'sign', secret_name: 'COLD_WALLET', kind: 'keypair', protection: 'protected', secret_unlock_material: material,
      ...(over.account ? { derivation: over.delivery?.derivation ?? derivation, account: over.account } : {}),
    },
  });
  const approve = async (request: VaultRequest, result: Record<string, unknown> = { scheme: 'schnorr-secp256k1-bip341-keypath', signature: 'ef'.repeat(64), recovery_id: null }) => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    api.signVaultDigest.mockResolvedValue({ ok: true });
    vault.signProtectedRequest.mockResolvedValue(result);
    openWindow();
    const onResolved = vi.fn();
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={onResolved} onCancel={vi.fn()} /></I18nextProvider>);
    const sign = screen.getByRole('button', { name: en.vaults.approval.sign }) as HTMLButtonElement;
    await vi.waitFor(() => expect(sign.disabled).toBe(false));
    fireEvent.click(sign);
    return onResolved;
  };

  it('completes with the persisted chain, account, Taproot type and signing context', async () => {
    const onResolved = await approve(walletSign(derivation));
    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'sign' }));
    expect(api.signVaultDigest).toHaveBeenCalledExactlyOnceWith({
      name: 'COLD_WALLET', request_id: 'vrq_wallet_sign', digest: '11'.repeat(32), scheme: 'schnorr-secp256k1-bip341-keypath',
      signature: { signature: 'ef'.repeat(64) }, chain: 'bitcoin', account: 1, address_type: 'p2tr', signing_context: btcContext,
    });
  });

  // Legacy and SegWit (docs/plans/vault-protected-bitcoin-address-types.md): the card names the type and
  // its own path from the request's account snapshot, and the sandbox gets the persisted type, scheme and
  // context; the completion repeats them with the DER signature as the sandbox returned it.
  const ecdsa = {
    p2pkh: { label: en.vaults.addresses.typeLegacy, path: "m/44'/0'/0'/0/1", address: '1Ak8PffB2meyfYnbXZR9EGfLfFZVpzJvQP', field: 'btc_legacy' },
    p2wpkh: { label: en.vaults.addresses.typeSegwit, path: "m/84'/0'/0'/0/1", address: 'bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g', field: 'btc_segwit' },
  } as const;
  const der = `3044022011${'11'.repeat(31)}022022${'22'.repeat(31)}`;
  const accountSnapshot = (type: 'p2pkh' | 'p2wpkh', extra: Record<string, unknown> = {}) => ({
    account: 1, name: 'cold', eth: '0x6Fac4D18c912343BF86fa7049364Dd4E424Ab9C0',
    btc_taproot: 'bc1p4qhjn9zdvkux4e44uhx8tc55attvtyu358kutcqkudyccelu0was9fqzwh',
    btc_segwit: ecdsa.p2wpkh.address, btc_legacy: ecdsa.p2pkh.address, solana: 'Hh8QwFUA6MtVu1qAoq12ucvFHNwCcVTV7hpWjeY1Hztb',
    paths: { evm: "m/44'/60'/0'/0/1", bitcoin: "m/86'/0'/0'/0/1", solana: "m/44'/501'/1'/0'" }, always_ask: true, last_signer: null,
    bitcoin_address_type: type, bitcoin_address: ecdsa[type].address, ...extra,
  });
  const ecdsaSign = (type: 'p2pkh' | 'p2wpkh', account: Record<string, unknown>, released?: unknown) => {
    const typed = { chain: 'bitcoin', account: 1, address_type: type };
    const context = { kind: `bitcoin-${type}-v1`, addressType: type, network: 'bitcoin', digest: '11'.repeat(32) };
    return { typed, context, request: walletSign(released ?? typed, { delivery: { scheme: 'ecdsa-secp256k1-der', signing_context: context, derivation: typed }, account }) };
  };

  it.each(['p2pkh', 'p2wpkh'] as const)('a %s request names its type and path, then completes with them and the DER signature', async (type) => {
    const { typed, context, request } = ecdsaSign(type, accountSnapshot(type, { bitcoin_path: ecdsa[type].path }));
    const onResolved = await approve(request, { scheme: 'ecdsa-secp256k1-der', signature: der, recovery_id: null });
    expect(screen.getByText(en.vaults.addresses.btcWithType.replace('{{type}}', ecdsa[type].label))).toBeTruthy();
    expect(screen.getByText(en.vaults.approval.path.replace('{{path}}', ecdsa[type].path))).toBeTruthy();
    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'sign' }));
    const [, sentContext, scheme] = vault.signProtectedRequest.mock.calls[0];
    expect([sentContext, scheme]).toEqual([context, 'ecdsa-secp256k1-der']);
    expect(api.signVaultDigest).toHaveBeenCalledExactlyOnceWith({
      name: 'COLD_WALLET', request_id: 'vrq_wallet_sign', digest: '11'.repeat(32), scheme: 'ecdsa-secp256k1-der',
      signature: { signature: der }, chain: 'bitcoin', account: 1, address_type: typed.address_type, signing_context: context,
    });
  });

  it.each(['p2pkh', 'p2wpkh'] as const)('a %s request whose snapshot has no path of its own never shows Taproot\'s', (type) => {
    const { request } = ecdsaSign(type, accountSnapshot(type));
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    expect(screen.getByText(en.vaults.addresses.btcWithType.replace('{{type}}', ecdsa[type].label))).toBeTruthy();
    expect(screen.queryByText(/m\/86'/)).toBeNull();
  });

  it.each([
    ['another account', { chain: 'bitcoin', account: 2, address_type: 'p2tr' }],
    ['another Bitcoin type', { chain: 'bitcoin', account: 1, address_type: 'p2wpkh' }],
    ['no type', { chain: 'bitcoin', account: 1 }],
    ['no derivation at all', undefined],
    ['an extra field', { ...derivation, path: "m/86'/0'/0'/0/1" }],
  ])('refuses a signed release naming %s, before the sandbox is asked', async (_label, released) => {
    const onResolved = await approve(walletSign(released));
    await vi.waitFor(() => expect(screen.getByText(en.vaults.approval.errors.failed)).toBeTruthy());
    expect(vault.signProtectedRequest).not.toHaveBeenCalled();
    expect(api.signVaultDigest).not.toHaveBeenCalled();
    expect(onResolved).not.toHaveBeenCalled();
  });
});

describe('VaultApprovalCard protected access approval', () => {
  it.each(['en', 'zh'] as const)('renders the actionable integrity error in %s through the real approval catch', async (language) => {
    await i18n.changeLanguage(language);
    const catalog = language === 'zh' ? zh : en;
    vault.approveProtectedRelease.mockRejectedValue(Object.assign(new Error('raw network diagnostic'), { code: 'sandbox_integrity_failed' }));
    openWindow();
    render(card());
    const approve = screen.getByRole('button', { name: i18n.t('vaults.approval.approve'), exact: true });
    await vi.waitFor(() => expect((approve as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(approve);
    expect(await screen.findByText(catalog.errors.sandbox_integrity_failed)).toBeTruthy();
    expect(screen.queryByText('raw network diagnostic')).toBeNull();
    expect(api.fulfillVaultAccessRequest).not.toHaveBeenCalled();
  });

  it.each([
    ['passkey-cancelled', en.vaults.protectedUnlock.errors.cancelled],
    ['operation-cancelled', null],
  ])('says %s in words or not at all, never as a code, and the request can be approved again', async (code, words) => {
    vault.approveProtectedRelease.mockRejectedValue(new Error(code));
    openWindow();
    render(card());
    await approveWhenReady();
    if (words) expect(await screen.findByText(words)).toBeTruthy();
    await vi.waitFor(() => expect(vault.approveProtectedRelease).toHaveBeenCalledOnce());
    await vi.waitFor(() => expect((screen.getByRole('button', { name: en.vaults.approval.approve }) as HTMLButtonElement).disabled).toBe(false));
    expect(screen.queryByText(code)).toBeNull();
    expect(screen.queryByText(en.vaults.approval.errors.failed)).toBeNull();
  });

  it('a request answered elsewhere offers nothing more, but an answer under way from here ends first', async () => {
    const view = (ended: boolean, onCancel = vi.fn()) => (
      <I18nextProvider i18n={i18n}><VaultApprovalCard request={protectedAccess} ended={ended} onResolved={vi.fn()} onCancel={onCancel} /></I18nextProvider>
    );
    let refuse: (err: Error) => void = () => undefined;
    vault.approveProtectedRelease.mockImplementation(() => new Promise((_resolve, reject) => { refuse = reject; }));
    openWindow();
    const { rerender } = render(view(false));
    await approveWhenReady();
    await vi.waitFor(() => expect(vault.approveProtectedRelease).toHaveBeenCalledOnce());
    rerender(view(true));
    expect(screen.queryByText(en.vaults.requests.deviceOpenNotPending)).toBeNull();
    await act(async () => refuse(new Error('sign request is not pending')));
    expect(screen.getByRole('status').textContent).toBe(en.vaults.requests.deviceOpenNotPending);
    expect(screen.queryByRole('button', { name: en.vaults.approval.approve })).toBeNull();
    const closed = vi.fn();
    rerender(view(true, closed));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.approval.close }));
    expect(closed).toHaveBeenCalledOnce();
  });

  it.each(['Operation cancelled', 'Request expired', 'Permission denied'])('preserves specific non-integrity failure: %s', async (message) => {
    vault.approveProtectedRelease.mockRejectedValue(new Error(message));
    openWindow();
    render(card());
    await approveWhenReady();
    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.queryByText(en.errors.sandbox_integrity_failed)).toBeNull();
  });

  // Per-record DEKs must survive secret-level grouping. Single-record approvals do not catch
  // deduplicating material by its base secret name or omitting standard always-ask field labels.
  it.each(['protected', 'standard'] as const)('groups %s fields by secret and releases every protected record', async (protection) => {
    const names = ['LOGIN', 'LOGIN.username', 'LOGIN.totp'];
    const unlockMaterial = protection === 'protected' ? names.map((name) => ({ name, kind: 'static', envelope })) : [];
    const request: VaultRequest = {
      ...protectedAccess, secret_name: 'LOGIN',
      card: {
        request_type: 'access', protection, secret_names: ['LOGIN'],
        protected_secret_names: protection === 'protected' ? ['LOGIN'] : [],
        grant_options: [{
          grant_id: 'grant_1', member_snapshot: ['LOGIN'], unlock_material: unlockMaterial,
          member_fields: [{ name: 'LOGIN', default_field: 'password', fields: ['password', 'username', 'totp'] }],
        }],
      },
    };
    const batch = issuedFor(300);
    api.createVaultAgentBindingsBatch.mockResolvedValue({
      ...batch, items: names.map((name) => ({ ...batch.items[0], name })),
    });
    vault.approveProtectedRelease.mockResolvedValue(names.map(() => blindBox));
    openWindow();
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    expect(screen.getByText('password · Default')).toBeTruthy();
    expect(screen.getByText('username')).toBeTruthy();
    expect(screen.getByText('totp')).toBeTruthy();
    expect(screen.queryByText('LOGIN.username')).toBeNull();
    if (protection === 'protected') {
      await approveWhenReady();
      await vi.waitFor(() => expect(api.fulfillVaultAccessRequest).toHaveBeenCalledOnce());
      expect(vault.approveProtectedRelease.mock.calls[0][0].map((item: { material: { name: string } }) => item.material.name)).toEqual(names);
      expect(api.fulfillVaultAccessRequest.mock.calls[0][1].deks.map((item: { name: string }) => item.name)).toEqual(names);
    } else {
      expect(api.createVaultAgentBindingsBatch).not.toHaveBeenCalled();
    }
  });

  it.each([
    { language: 'en', labels: ['One-time', '5 min', '30 min', '1 hour'] },
    { language: 'zh', labels: ['仅一次', '5 分钟', '30 分钟', '1 小时'] },
  ] as const)('offers one-time, 5 min, 30 min and 1 hour in order in $language', async ({ language, labels }) => {
    await i18n.changeLanguage(language);
    render(card());
    const radios = await screen.findAllByRole('radio');
    expect(radios.map((radio) => radio.textContent)).toEqual(labels);
    expect(radios.map((radio) => radio.getAttribute('aria-checked'))).toEqual(['false', 'true', 'false', 'false']);
  });

  it.each([
    { label: /^One-time$/, duration: 'one-time' },
    { label: /^5 min$/, duration: 300 },
    { label: /^30 min$/, duration: 1800 },
    { label: /^1 hour$/, duration: 3600 },
  ])('issues the contexts for $duration when it is picked', async ({ label, duration }) => {
    const remembered = duration === 300 ? 1800 : 300;
    api.getVaultSettings.mockResolvedValue({ ok: true, settings: { last_grant_ttl: remembered } });
    render(card());
    // Let the remembered choice seed the card first, so the pick is a real change from it.
    await vi.waitFor(() => expect(screen.getByRole('radio', { name: remembered === 300 ? '5 min' : '30 min' }).getAttribute('aria-checked')).toBe('true'));
    fireEvent.click(await screen.findByRole('radio', { name: label }));
    await vi.waitFor(() =>
      expect(api.createVaultAgentBindingsBatch).toHaveBeenLastCalledWith({ request_id: 'vrq_access', grant_duration: duration }),
    );
  });

  it.each([
    { remembered: 900, checked: '5 min' },
    { remembered: 1800, checked: '30 min' },
    { remembered: 3600, checked: '1 hour' },
    { remembered: 'one-time', checked: 'One-time' },
  ])('seeds the card with $checked from a remembered $remembered', async ({ remembered, checked }) => {
    const read = Promise.resolve({ ok: true, settings: { last_grant_ttl: remembered } });
    api.getVaultSettings.mockReturnValue(read);
    render(card());
    // The remembered read has been consumed before the card is judged, so 5 min is not just the default.
    await read;
    await vi.waitFor(() => expect(screen.getByRole('radio', { name: checked }).getAttribute('aria-checked')).toBe('true'));
    expect(screen.getAllByRole('radio').filter((radio) => radio.getAttribute('aria-checked') === 'true')).toHaveLength(1);
  });

  it('keeps a one-shot request locked on one-time', async () => {
    const oneShot = {
      ...protectedAccess,
      card: { ...protectedAccess.card, grant_options: [{ ...protectedAccess.card.grant_options[0], one_shot: true }] },
    } satisfies VaultRequest;
    api.getVaultSettings.mockResolvedValue({ ok: true, settings: { last_grant_ttl: 3600 } });
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={oneShot} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    const radios = await screen.findAllByRole('radio');
    expect(radios.map((radio) => radio.getAttribute('aria-checked'))).toEqual(['true', 'false', 'false', 'false']);
    expect(radios.every((radio) => (radio as HTMLButtonElement).disabled)).toBe(true);
  });

  it.each([
    { approving: 'the remembered duration', remembered: 3600, pick: null, duration: 3600 },
    { approving: 'a duration picked on the card', remembered: 300, pick: /^30 min$/, duration: 1800 },
  ])('claims the contexts issued before the click for $approving', async ({ remembered, pick, duration }) => {
    api.getVaultSettings.mockResolvedValue({ ok: true, settings: { last_grant_ttl: remembered } });
    let release: (boxes: BlindBox[]) => void = () => undefined;
    vault.approveProtectedRelease.mockImplementation(() => new Promise<BlindBox[]>((resolve) => (release = resolve)));
    const { popup, open } = openWindow();

    render(card());
    await vi.waitFor(() => expect(api.createVaultAgentBindingsBatch).toHaveBeenCalled());
    if (pick) fireEvent.click(await screen.findByRole('radio', { name: pick }));
    await vi.waitFor(() =>
      expect(api.createVaultAgentBindingsBatch).toHaveBeenLastCalledWith({ request_id: 'vrq_access', grant_duration: duration }),
    );
    await approveWhenReady();
    const issuesBeforeClick = api.createVaultAgentBindingsBatch.mock.calls.length;

    expect(open).toHaveBeenCalledOnce();
    await vi.waitFor(() => expect(vault.approveProtectedRelease).toHaveBeenCalledOnce());
    const [items, authorizationWindow] = vault.approveProtectedRelease.mock.calls[0];
    expect(open.mock.calls[0][0]).toBe('about:blank');
    expect(authorizationWindow).toMatch(/^[a-f0-9]{32}$/);
    expect(items.map((item: { context: unknown }) => item.context)).toEqual([{ issuedFor: duration }]);

    vi.advanceTimersByTime(60_000);
    expect(api.createVaultAgentBindingsBatch).toHaveBeenCalledTimes(issuesBeforeClick);

    release([blindBox]);
    await vi.waitFor(() => expect(api.fulfillVaultAccessRequest).toHaveBeenCalledOnce());
    expect(api.fulfillVaultAccessRequest.mock.calls[0][1]).toMatchObject({
      grant_duration: duration,
      deks: [{ name: 'PROTON_BRIDGE_SMTP_PASSWORD', approval: { nonce: `nonce-${duration}` } }],
    });
    expect(popup.close).toHaveBeenCalledOnce();
  });

  it('retries an access approval that could not load the secure code with the duration the card shows now', async () => {
    api.getVaultSettings.mockResolvedValue({ ok: true, settings: { last_grant_ttl: 300 } });
    vault.approveProtectedRelease.mockRejectedValueOnce(Object.assign(new Error('slow'), { code: 'sandbox_unreachable' }));
    openWindow();
    render(card());
    await vi.waitFor(() => expect(api.createVaultAgentBindingsBatch).toHaveBeenCalled());
    await approveWhenReady();
    expect(await screen.findByText(en.errors.sandbox_unreachable)).toBeTruthy();
    // Changed after the failure: Retry grants what the card shows now, not the first click's choice.
    vault.approveProtectedRelease.mockResolvedValueOnce([blindBox]);
    fireEvent.click(await screen.findByRole('radio', { name: /^30 min$/ }));
    await vi.waitFor(() =>
      expect(api.createVaultAgentBindingsBatch).toHaveBeenLastCalledWith({ request_id: 'vrq_access', grant_duration: 1800 }),
    );
    const retry = screen.getByRole('button', { name: en.vaults.requests.retry }) as HTMLButtonElement;
    await vi.waitFor(() => expect(retry.disabled).toBe(false));
    fireEvent.click(retry);
    await vi.waitFor(() => expect(api.fulfillVaultAccessRequest).toHaveBeenCalledOnce());
    expect(api.fulfillVaultAccessRequest.mock.calls[0][1]).toMatchObject({ grant_duration: 1800 });
  });

  it('shows a single custom field label in an access approval', () => {
    const request: VaultRequest = {
      ...protectedAccess,
      card: {
        request_type: 'access', protection: 'standard', secret_names: ['LOGIN'], protected_secret_names: [],
        grant_options: [{
          grant_id: 'grant_1', member_snapshot: ['LOGIN'], unlock_material: [],
          member_fields: [{ name: 'LOGIN', default_field: 'password', fields: ['password'] }],
        }],
      },
    };
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    expect(screen.getByText('password · Default')).toBeTruthy();
  });

  // client are ready, so a click never has to wait on either after opening the window. Without the
  // wait (the regression), a click right after the card opens or the duration changes, or on a page
  // whose sandbox client is still building, reaches the daemon or the sandbox only after the window
  // opened. The claim case above only clicks once everything is ready.
  it('keeps approve waiting while the contexts or the sandbox client are not ready', async () => {
    const replies: Array<() => void> = [];
    api.createVaultAgentBindingsBatch.mockImplementation(
      ({ grant_duration }: { grant_duration: VaultGrantDuration }) =>
        new Promise((resolve) => replies.push(() => resolve(issuedFor(grant_duration)))),
    );
    useVaultSandboxWarm.mockReturnValue(false);

    const { rerender } = render(card());
    await vi.waitFor(() => expect(replies.length).toBeGreaterThan(0));
    expect(approveButton().disabled).toBe(true);
    for (const reply of replies.splice(0)) reply();
    await vi.waitFor(() => expect(api.createVaultAgentBindingsBatch).toHaveBeenCalled());
    expect(approveButton().disabled).toBe(true);

    useVaultSandboxWarm.mockReturnValue(true);
    rerender(card());
    await vi.waitFor(() => expect(approveButton().disabled).toBe(false));

    fireEvent.click(await screen.findByRole('radio', { name: /^30 min$/ }));
    await vi.waitFor(() => expect(approveButton().disabled).toBe(true));
    await vi.waitFor(() => expect(replies.length).toBe(1));
    replies.splice(0)[0]();
    await vi.waitFor(() => expect(approveButton().disabled).toBe(false));
  });

  // Contract: a claim judges the contexts' age from when their request left, not from when the
  // reply arrived. A page frozen while the request was out (iOS backgrounding) receives the reply
  // late; timing it from arrival (the regression) hands the sandbox contexts that are already too
  // old, or expired for a one-time grant. The cases above never delay a reply, so they cannot see this.
  it('issues fresh contexts when the prepared request left too long ago', async () => {
    let answerFirst: () => void = () => undefined;
    const stale = { ...issuedFor(300), items: [{ ...issuedFor(300).items[0], context: { stale: true } }] };
    api.createVaultAgentBindingsBatch.mockImplementationOnce(() => new Promise((resolve) => (answerFirst = () => resolve(stale))));
    vault.approveProtectedRelease.mockResolvedValue([blindBox]);
    openWindow();
    const sent = Date.now();
    const now = vi.spyOn(Date, 'now');

    render(card());
    await vi.waitFor(() => expect(api.createVaultAgentBindingsBatch).toHaveBeenCalled());
    now.mockReturnValue(sent + 25_000);
    answerFirst();
    await approveWhenReady();

    await vi.waitFor(() => expect(vault.approveProtectedRelease).toHaveBeenCalledOnce());
    expect(vault.approveProtectedRelease.mock.calls[0][0].map((item: { context: unknown }) => item.context)).toEqual([{ issuedFor: 300 }]);
  });

  // Delete has no grant options: field labels must come from the public card
  // payload, not a grant fixture that the request producer never emits.
  it.each([
    { defaultField: 'password', fields: ['password', 'username'], label: 'password, username' },
    { defaultField: 'username', fields: ['username'], label: 'username' },
  ])('shows every field removed from a $label delete request', ({ defaultField, fields, label }) => {
    const request: VaultRequest = {
      ...deleteRequest,
      secret_name: 'LOGIN',
      card: {
        ...deleteRequest.card,
        secret_name: 'LOGIN',
        default_field: defaultField,
        fields,
      },
    };
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
    expect(screen.getByText(`Deleting removes all fields: ${label}`)).toBeTruthy();
  });
  it('disables delete approval for editors without instance management', async () => {
    authorization.capabilities.can_manage_instance = false;
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={deleteRequest} onResolved={onResolved} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    const deleteButton = screen.getByRole('button', { name: /^delete$/i });
    const denyButton = screen.getByRole('button', { name: /^deny$/i });
    expect(deleteButton.disabled).toBe(true);
    expect(denyButton.disabled).toBe(false);
    expect(screen.getByText('Deleting needs instance management access. You can still deny this request.')).toBeTruthy();
    fireEvent.click(denyButton);
    expect(api.denyVaultRequest).toHaveBeenCalledWith('vrq_delete');
    expect(api.approveVaultDeleteRequest).not.toHaveBeenCalled();
  });

  it('keeps the destructive confirmation open and shows an approval failure', async () => {
    api.approveVaultDeleteRequest.mockResolvedValue({ ok: false, message: 'Delete failed' });
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={protectedDeleteRequest} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    fireEvent.click(screen.getAllByRole('button', { name: /^delete$/i })[0]);
    await vi.waitFor(() => expect(screen.getByRole('button', { name: /^delete \(/i })).toBeTruthy());
    act(() => vi.advanceTimersByTime(5_000));
    const confirmButton = screen.getByRole('button', { name: /^delete(?: \(\d+\))?$/i });
    await vi.waitFor(() => expect(confirmButton.disabled).toBe(false));
    fireEvent.click(confirmButton);

    await vi.waitFor(() => expect(within(screen.getByRole('dialog', { name: /Delete "OLD_TOKEN"/i })).getByText('Delete failed')).toBeTruthy());
    expect(screen.getByRole('button', { name: /^delete$/i })).toBeTruthy();
  });

  it('offers Authorize avault when a standard signature needs the Keychain authorization', async () => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    api.getAvaultAuthorization.mockResolvedValue({ ok: true, required: true, detected_at: null, attempt: null });
    api.signVaultDigest.mockRejectedValue(
      Object.assign(new Error('avault sign failed: run `avault key authorize`'), { code: 'avault_authorization_required' }),
    );
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={standardSignRequest} onResolved={onResolved} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: en.vaults.approval.sign }));

    await vi.waitFor(() => expect(screen.getByRole('button', { name: en.vaults.avaultAuthorization.action })).toBeTruthy());
    expect(screen.queryByText(/avault key authorize/)).toBeNull();
    expect(onResolved).not.toHaveBeenCalled();
  });

  it('summarizes a Solana message by size, keeps every byte and the whole address in Details, then approves with that message', async () => {
    api.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [{ name: 'SOLANA_KEY', signing_addresses: { solana: solanaAddress } }],
    });
    api.signVaultDigest.mockResolvedValue({ ok: true });
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={solanaSignRequest} onResolved={onResolved} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    // The summary names a message and its size, never a hash, and never the bytes themselves.
    expect(screen.getByText(en.vaults.approval.message)).toBeTruthy();
    expect(screen.getByText('150 bytes')).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.digest)).toBeNull();
    expect(screen.getByText('ed25519')).toBeTruthy();
    expect(screen.queryByText(solanaMessage)).toBeNull();
    // The signing identity is the Solana address only, never an EVM or Bitcoin one.
    await vi.waitFor(() => expect(screen.getByText(solanaAddress)).toBeTruthy());
    expect(screen.getByText(en.vaults.addresses.solana)).toBeTruthy();
    expect(screen.queryByText(en.vaults.addresses.eth)).toBeNull();

    // Details holds every byte that will be signed and the address in full, beside its row.
    const details = screen.getByRole('button', { name: en.vaults.approval.details });
    expect(details.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(details);
    expect(details.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText(solanaMessage)).toBeTruthy();
    expect(screen.getAllByText(solanaAddress)).toHaveLength(2);

    fireEvent.click(screen.getByRole('button', { name: en.vaults.approval.sign }));

    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'sign' }));
    expect(api.signVaultDigest).toHaveBeenCalledTimes(1);
    expect(api.signVaultDigest).toHaveBeenCalledWith({
      name: 'SOLANA_KEY',
      request_id: 'vrq_solana',
      message_hex: solanaMessage,
      scheme: 'ed25519',
    });
  });

  it('approves an empty Solana message as an empty message, not as a missing one', async () => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    api.signVaultDigest.mockResolvedValue({ ok: true });
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard
          request={{ ...solanaSignRequest, delivery: { message_hex: '', scheme: 'ed25519' } }}
          onResolved={onResolved}
          onCancel={vi.fn()}
        />
      </I18nextProvider>,
    );

    expect(screen.getByText(en.vaults.approval.emptyMessage)).toBeTruthy();
    // Nothing to keep in full: no bytes, and no address was listed for this key.
    expect(screen.queryByRole('button', { name: en.vaults.approval.details })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.approval.sign }));

    await vi.waitFor(() => expect(onResolved).toHaveBeenCalled());
    expect(api.signVaultDigest).toHaveBeenCalledWith({
      name: 'SOLANA_KEY',
      request_id: 'vrq_solana',
      message_hex: '',
      scheme: 'ed25519',
    });
  });

  it('refuses to approve a Solana request that lost its message', async () => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard
          request={{ ...solanaSignRequest, delivery: { digest: '00'.repeat(32), scheme: 'ed25519' } }}
          onResolved={onResolved}
          onCancel={vi.fn()}
        />
      </I18nextProvider>,
    );

    // A digest is never shown or sent in place of the message.
    expect(screen.queryByText('00'.repeat(32))).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.approval.sign }));

    await vi.waitFor(() => expect(screen.getByText(en.vaults.approval.errors.missingMessage)).toBeTruthy());
    expect(api.signVaultDigest).not.toHaveBeenCalled();
    expect(onResolved).not.toHaveBeenCalled();
  });

  it('renders and approves a standard delete request in one click', async () => {
    const onResolved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={deleteRequest} onResolved={onResolved} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    expect(screen.getByText('Old credential')).toBeTruthy();
    expect(screen.getByText('rotated')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /^delete$/i }));
    await vi.waitFor(() => expect(api.approveVaultDeleteRequest).toHaveBeenCalledWith('vrq_delete'));
    expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'delete' });
  });
});

// A seed-phrase wallet's sign request: the card shows the account as it was when the Agent asked
// (the stored snapshot, not the wallet's current row), and the approval repeats chain, account and
// the stored signing context exactly (docs/plans/vault-hd-wallets.md).
describe('seed-phrase wallet sign approval', () => {
  const snapshot = {
    account: 1, name: 'trading', eth: '0x6Fac4D18c912343BF86fa7049364Dd4E424Ab9C0',
    btc_taproot: 'bc1p4qhjn9zdvkux4e44uhx8tc55attvtyu358kutcqkudyccelu0was9fqzwh', solana: 'Hh8QwFUA6MtVu1qAoq12ucvFHNwCcVTV7hpWjeY1Hztb',
    paths: { evm: "m/44'/60'/0'/0/1", bitcoin: "m/86'/0'/0'/0/1", solana: "m/44'/501'/1'/0'" }, always_ask: true, last_signer: null,
  };
  const hdSign = {
    ...standardSignRequest,
    id: 'vrq_hd',
    secret_name: 'AGENT_WALLET',
    delivery: {
      digest: '11'.repeat(32), scheme: 'ecdsa-secp256k1-recoverable', derivation: { chain: 'evm', account: 1 },
      signing_context: { kind: 'evm-transaction', digestAlgorithm: 'keccak256', chainId: 11155111 },
    },
    card: { request_type: 'sign', secret_name: 'AGENT_WALLET', kind: 'keypair', protection: 'standard', derivation: { chain: 'evm', account: 1 }, account: snapshot },
  } as unknown as VaultRequest;

  it('shows the stored account and path, signs as its address, and approves with chain, account and context', async () => {
    // The live row has moved on (other addresses): the card must not use it.
    api.listVaultSecrets.mockResolvedValue({ secrets: [{ name: 'AGENT_WALLET', signing_addresses: { eth: '0xLIVE' } }] });
    api.signVaultDigest.mockResolvedValue({ ok: true });
    const onResolved = vi.fn();
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={hdSign} onResolved={onResolved} onCancel={vi.fn()} /></I18nextProvider>);
    expect(screen.getByText('#1')).toBeTruthy();
    expect(screen.getByText('trading')).toBeTruthy();
    expect(screen.getByText(en.vaults.approval.path.replace('{{path}}', "m/44'/60'/0'/0/1"))).toBeTruthy();
    expect(screen.getByText(snapshot.eth)).toBeTruthy();
    expect(screen.queryByText('0xLIVE')).toBeNull();
    // A context rides along, but this path never decodes or checks it: still a blind signature.
    expect(screen.getByText(en.vaults.approval.rawDigestNote)).toBeTruthy();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: i18n.t('vaults.approval.sign'), exact: true })); });
    await vi.waitFor(() => expect(api.signVaultDigest).toHaveBeenCalledExactlyOnceWith({
      name: 'AGENT_WALLET', request_id: 'vrq_hd', digest: '11'.repeat(32), scheme: 'ecdsa-secp256k1-recoverable',
      chain: 'evm', account: 1, signing_context: { kind: 'evm-transaction', digestAlgorithm: 'keccak256', chainId: 11155111 },
    }));
    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind: 'approved', requestType: 'sign' }));
  });
});

it('says plainly that a standard raw hash with no context is a blind signature', () => {
  api.listVaultSecrets.mockResolvedValue({ secrets: [] });
  render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={standardSignRequest} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
  expect(screen.getByText(en.vaults.approval.rawDigestNote)).toBeTruthy();
});

it('does not sign with a wallet this browser blocked after a failed address check', async () => {
  const { blockHdWallet, unblockHdWallet } = await import('@/lib/vaultHdQuarantine');
  api.listVaultSecrets.mockResolvedValue({ secrets: [] });
  blockHdWallet('AGENT_WALLET');
  const request = {
    ...standardSignRequest, id: 'vrq_hd_blocked', secret_name: 'AGENT_WALLET',
    delivery: { digest: '11'.repeat(32), scheme: 'ecdsa-secp256k1-recoverable', derivation: { chain: 'evm', account: 0 } },
    card: { request_type: 'sign', secret_name: 'AGENT_WALLET', kind: 'keypair', protection: 'standard', derivation: { chain: 'evm', account: 0 } },
  } as unknown as VaultRequest;
  render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
  expect(screen.getByText(en.vaults.hd.blocked)).toBeTruthy();
  expect((screen.getByRole('button', { name: i18n.t('vaults.approval.sign'), exact: true }) as HTMLButtonElement).disabled).toBe(true);
  unblockHdWallet('AGENT_WALLET');
});

it('shows a wallet Solana approval the account snapshot address in the message details too', async () => {
  api.listVaultSecrets.mockResolvedValue({ secrets: [{ name: 'AGENT_WALLET' }] });
  const snapshot = { account: 2, name: null, eth: '0xE', btc_taproot: 'bc1pB', solana: 'SoLsnapshotAddress111', paths: { evm: '', bitcoin: '', solana: "m/44'/501'/2'/0'" }, always_ask: true, last_signer: null };
  const request = {
    ...standardSignRequest, id: 'vrq_hd_sol', secret_name: 'AGENT_WALLET',
    delivery: { message_hex: '0102', scheme: 'ed25519', derivation: { chain: 'solana', account: 2 }, signing_context: { kind: 'solana-message' } },
    card: { request_type: 'sign', secret_name: 'AGENT_WALLET', kind: 'keypair', protection: 'standard', derivation: { chain: 'solana', account: 2 }, account: snapshot },
  } as unknown as VaultRequest;
  render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
  const details = screen.queryByRole('button', { name: i18n.t('vaults.approval.details') });
  if (details) fireEvent.click(details);
  expect(screen.getAllByText('SoLsnapshotAddress111').length).toBeGreaterThanOrEqual(2);
});


it.each([
  ['p2wpkh', 'ecdsa-secp256k1-der', 'bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g', "m/84'/0'/0'/0/1"],
  ['p2pkh', 'ecdsa-secp256k1-der', '1Ak8PffB2meyfYnbXZR9EGfLfFZVpzJvQP', "m/44'/0'/0'/0/1"],
  ['p2tr', 'schnorr-secp256k1-bip341-keypath', 'bc1p4qhjn9zdvkux4e44uhx8tc55attvtyu358kutcqkudyccelu0was9fqzwh', "m/86'/0'/0'/0/1"],
] as const)('a seed-wallet Bitcoin approval signs as the requested type (%s): its address and path, not Taproot by default', async (type, scheme, address, path) => {
  api.listVaultSecrets.mockResolvedValue({ secrets: [{ name: 'AGENT_WALLET' }] });
  const taproot = 'bc1p4qhjn9zdvkux4e44uhx8tc55attvtyu358kutcqkudyccelu0was9fqzwh';
  const account = {
    account: 1, name: null, eth: '0x6Fac4D18c912343BF86fa7049364Dd4E424Ab9C0', btc_taproot: taproot, solana: 'Hh8QwFUA6MtVu1qAoq12ucvFHNwCcVTV7hpWjeY1Hztb',
    paths: { evm: "m/44'/60'/0'/0/1", bitcoin: "m/86'/0'/0'/0/1", solana: "m/44'/501'/1'/0'" }, always_ask: true, last_signer: null,
    bitcoin_address_type: type, bitcoin_address: address, bitcoin_path: path,
  };
  const request = {
    ...standardSignRequest, id: `vrq_hd_btc_${type}`, secret_name: 'AGENT_WALLET',
    delivery: { digest: '22'.repeat(32), scheme, derivation: { chain: 'bitcoin', account: 1, address_type: type } },
    card: { request_type: 'sign', secret_name: 'AGENT_WALLET', kind: 'keypair', protection: 'standard', derivation: { chain: 'bitcoin', account: 1 }, account },
  } as unknown as VaultRequest;
  render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
  expect(screen.getByText(address)).toBeTruthy();
  expect(screen.getByText(en.vaults.approval.path.replace('{{path}}', path))).toBeTruthy();
  const typeLabel = { p2tr: en.vaults.addresses.typeTaproot, p2wpkh: en.vaults.addresses.typeSegwit, p2pkh: en.vaults.addresses.typeLegacy }[type];
  expect(screen.getByText(en.vaults.addresses.btcWithType.replace('{{type}}', typeLabel))).toBeTruthy();
  if (type !== 'p2tr') expect(screen.queryByText(taproot)).toBeNull();
});

it.each([['p2pkh'], ['p2wpkh'], ['p2tr'], [undefined]] as const)('approving a seed-wallet Bitcoin request sends back its address type exactly (%s)', async (type) => {
  api.listVaultSecrets.mockResolvedValue({ secrets: [{ name: 'AGENT_WALLET' }] });
  api.signVaultDigest.mockResolvedValue({ ok: true });
  const account = {
    account: 0, name: null, eth: '0x9858EfFD232B4033E47d90003D41EC34EcaEda94', btc_taproot: 'bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr',
    solana: 'HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk', paths: { evm: "m/44'/60'/0'/0/0", bitcoin: "m/86'/0'/0'/0/0", solana: "m/44'/501'/0'/0'" },
    always_ask: true, last_signer: null,
  };
  const derivation = { chain: 'bitcoin', account: 0, ...(type ? { address_type: type } : {}) };
  const scheme = type === 'p2pkh' || type === 'p2wpkh' ? 'ecdsa-secp256k1-der' : 'schnorr-secp256k1-bip341-keypath';
  const request = {
    ...standardSignRequest, id: `vrq_hd_btc_send_${type ?? 'none'}`, secret_name: 'AGENT_WALLET',
    delivery: { digest: '33'.repeat(32), scheme, derivation },
    card: { request_type: 'sign', secret_name: 'AGENT_WALLET', kind: 'keypair', protection: 'standard', derivation, account },
  } as unknown as VaultRequest;
  render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={vi.fn()} onCancel={vi.fn()} /></I18nextProvider>);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: i18n.t('vaults.approval.sign'), exact: true })); });
  await vi.waitFor(() => expect(api.signVaultDigest).toHaveBeenCalledOnce());
  const body = api.signVaultDigest.mock.calls[0][0] as Record<string, unknown>;
  expect(body.chain).toBe('bitcoin');
  if (type) expect(body.address_type).toBe(type);
  else expect(body).not.toHaveProperty('address_type');
});

// Contract: a pending Solana (`ed25519`) sign approval carries one neutral hint that a Solana
// transaction is usually valid for only a minute or two unless it uses a durable nonce. The card parses
// nothing, so every pending `ed25519` input gets the same hint, a durable-nonce message included; no
// other request, and no request this card or the daemon has settled, shows it.
describe('Solana transaction-lifetime hint', () => {
  const hint = { en: en.vaults.approval.solanaBlockhashHint, zh: zh.vaults.approval.solanaBlockhashHint };
  // A legacy message whose first instruction is System AdvanceNonceAccount: its "recent blockhash"
  // is the nonce value. The card treats it exactly like any other message.
  const durableNonceMessage =
    '01000204'
    + 'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a'
    + '3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c'
    + '06a7d517192c568ee08a845f73d29788cf035c3145b21ab344d8062ea9400000'
    + '0000000000000000000000000000000000000000000000000000000000000000'
    + '2a'.repeat(32)
    + '0103030102000404000000';
  const hdAccount = {
    account: 2, name: null, eth: '0xE', btc_taproot: 'bc1pB', solana: 'SoLsnapshotAddress111',
    paths: { evm: '', bitcoin: '', solana: "m/44'/501'/2'/0'" }, always_ask: true, last_signer: null,
  };
  const hdSolana = {
    ...solanaSignRequest, id: 'vrq_hd_sol', secret_name: 'AGENT_WALLET',
    delivery: { message_hex: solanaMessage, scheme: 'ed25519', derivation: { chain: 'solana', account: 2 }, signing_context: { kind: 'solana-message' } },
    card: { request_type: 'sign', secret_name: 'AGENT_WALLET', kind: 'keypair', protection: 'standard', derivation: { chain: 'solana', account: 2 }, account: hdAccount },
  } as unknown as VaultRequest;
  const protectedSolana = {
    ...solanaSignRequest,
    card: { ...solanaSignRequest.card, protection: 'protected', secret_unlock_material: { name: 'SOLANA_KEY', kind: 'keypair', envelope } },
  } as unknown as VaultRequest;
  const renderCard = (request: VaultRequest, onResolved = vi.fn()) =>
    render(<I18nextProvider i18n={i18n}><VaultApprovalCard request={request} onResolved={onResolved} onCancel={vi.fn()} /></I18nextProvider>);

  beforeEach(() => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
  });

  it('ships the approved wording in both languages', () => {
    expect(hint.en).toBe('Solana transactions are usually valid for only a minute or two. If you approve later, this one may have expired and will need to be requested again. Transactions that use a durable nonce are not affected.');
    expect(hint.zh).toBe('Solana 交易通常只在一两分钟内有效。批准晚了，这笔交易可能已经过期，需要重新发起；使用持久 nonce 的交易不受此限。');
  });

  it.each([
    ['a standard key, recent-blockhash message', solanaSignRequest],
    ['a standard key, durable-nonce message', { ...solanaSignRequest, delivery: { message_hex: durableNonceMessage, scheme: 'ed25519' } }],
    ['a standard key, empty raw message', { ...solanaSignRequest, delivery: { message_hex: '', scheme: 'ed25519' } }],
    ['a seed-phrase wallet Solana account', hdSolana],
    ['a protected key', protectedSolana],
  ] as Array<[string, VaultRequest]>)('shows the hint in en and zh on a pending request from %s', async (_label, request) => {
    for (const language of ['en', 'zh'] as const) {
      await i18n.changeLanguage(language);
      renderCard(request);
      expect(screen.getByText(hint[language]).getAttribute('role')).toBe('note');
      cleanup();
    }
  });

  it.each(['approved', 'completed', 'fulfilled', 'denied', 'expired', 'failed'])('hides the hint on a Solana request whose status is %s', (status) => {
    renderCard({ ...solanaSignRequest, status });
    expect(screen.queryByText(hint.en)).toBeNull();
  });

  it.each([
    ['a secp256k1 digest sign request', standardSignRequest],
    ['a seed-phrase wallet EVM sign request', { ...hdSolana, delivery: { digest: '11'.repeat(32), scheme: 'ecdsa-secp256k1-recoverable', derivation: { chain: 'evm', account: 2 } } }],
    ['an access request', protectedAccess],
    ['a delete request', deleteRequest],
  ] as Array<[string, VaultRequest]>)('hides the hint on %s', (_label, request) => {
    renderCard(request);
    expect(screen.queryByText(hint.en)).toBeNull();
  });

  it.each([
    ['signing', 'sign', 'approved'],
    ['denying', 'deny', 'denied'],
  ] as const)('hides the hint once this card settles the request by %s it', async (_label, button, kind) => {
    api.signVaultDigest.mockResolvedValue({ ok: true });
    const onResolved = vi.fn();
    renderCard(solanaSignRequest, onResolved);
    expect(screen.getByText(hint.en)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.approval[button] }));
    await vi.waitFor(() => expect(onResolved).toHaveBeenCalledWith({ kind, requestType: 'sign' }));
    expect(screen.queryByText(hint.en)).toBeNull();
  });
});

// Contract: on narrow viewports (e.g. 360px phone in English), the session-scope label must stay on
// one line and the action buttons must wrap onto a second row underneath it instead of squeezing
// "This session only" / "Bound to this session" onto multiple lines, while preserving DOM focus
// order (toggle -> Deny -> Approve) and the switch's accessible name.
describe('VaultApprovalCard narrow-width footer layout', () => {
  const standardAccess: VaultRequest = {
    ...protectedAccess,
    id: 'vrq_standard_access',
    secret_name: 'OPENAI_API_KEY',
    card: {
      request_type: 'access',
      protection: 'standard',
      secret_names: ['OPENAI_API_KEY'],
      protected_secret_names: [],
      grant_options: [{ grant_id: 'grant_std', unlock_material: [] }],
    },
  };

  it.each(['en', 'zh'] as const)('keeps the session toggle label single-line and allows footer wrapping in %s', async (language) => {
    await i18n.changeLanguage(language);
    const copy = language === 'zh' ? zh : en;
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={standardAccess} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    const toggle = screen.getByRole('switch', { name: copy.vaults.approval.thisSessionOnly });
    const label = toggle.closest('label');
    const footer = label?.parentElement;
    const deny = screen.getByRole('button', { name: copy.vaults.approval.deny });
    const approve = screen.getByRole('button', { name: copy.vaults.approval.approve });

    expect(label?.className).toContain('whitespace-nowrap');
    expect(label?.className).toContain('shrink-0');
    expect(footer?.className).toContain('flex-wrap');
    // Preserve focus order: toggle -> Deny -> Approve.
    expect(Boolean(toggle.compareDocumentPosition(deny) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(deny.compareDocumentPosition(approve) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
  });

  it('keeps the protected session-bound label single-line inside the wrapping footer', () => {
    const protectedWithSession: VaultRequest = {
      ...protectedAccess,
      session: { id: 'ses_sync', title: 'Sync', label: null, platform: 'slack', scope_kind: 'channel', is_workbench: false },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={protectedWithSession} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    const badge = screen.getByText(en.vaults.approval.sessionBound);
    expect(badge.className).toContain('whitespace-nowrap');
    expect(badge.className).toContain('shrink-0');
    expect(badge.parentElement?.className).toContain('flex-wrap');
  });
});

describe('VaultApprovalCard human-review order, reason, and silence visibility', () => {
  const baseSession = {
    id: 'sessyzd633d4e',
    title: 'Supabase dev key rotation',
    label: null,
    platform: 'web',
    scope_kind: 'channel',
    is_workbench: false,
  };

  it('orders details as Session -> Reason -> Command/Egress -> Secret and shows reason with command', async () => {
    await i18n.changeLanguage('en');
    const req: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_reason_cmd',
      secret_name: 'DEPLOY_TOKEN',
      session: baseSession,
      card: {
        request_type: 'access',
        protection: 'standard',
        secret_names: ['DEPLOY_TOKEN'],
        protected_secret_names: [],
        reason: 'Sync nightly embeddings index',
        command: 'python scripts/sync.py --since 2026-12-01',
        egress: 'POST api.openai.com/v1/embeddings',
        grant_options: [{ grant_id: 'grt_1', unlock_material: [] }],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    const sessionEl = screen.getByText('Supabase dev key rotation');
    const reasonEl = screen.getByText('Sync nightly embeddings index');
    const commandEl = screen.getByText('python scripts/sync.py --since 2026-12-01');
    const egressEl = screen.getByText('POST api.openai.com/v1/embeddings');
    const secretEl = screen.getByText('DEPLOY_TOKEN');

    expect(Boolean(sessionEl.compareDocumentPosition(reasonEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(reasonEl.compareDocumentPosition(commandEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(commandEl.compareDocumentPosition(egressEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(egressEl.compareDocumentPosition(secretEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(screen.queryByText(en.vaults.approval.noReason)).toBeNull();
  });

  it('omits the silence line when a command is present without a reason', async () => {
    await i18n.changeLanguage('en');
    const req: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_cmd_only',
      secret_name: 'DEPLOY_TOKEN',
      session: baseSession,
      card: {
        request_type: 'access',
        protection: 'standard',
        secret_names: ['DEPLOY_TOKEN'],
        protected_secret_names: [],
        command: 'bash deploy.sh --env staging',
        grant_options: [{ grant_id: 'grt_2', unlock_material: [] }],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    expect(screen.getByText('bash deploy.sh --env staging')).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.noReason)).toBeNull();
  });

  it.each(['en', 'zh'] as const)('makes silence visible when neither reason nor command/egress was given (%s)', async (language) => {
    await i18n.changeLanguage(language);
    const copy = language === 'zh' ? zh : en;
    const req: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_silent',
      secret_name: 'LEGACY_TOKEN',
      session: baseSession,
      delivery: {},
      card: {
        request_type: 'access',
        protection: 'standard',
        secret_names: ['LEGACY_TOKEN'],
        protected_secret_names: [],
        grant_options: [{ grant_id: 'grt_3', unlock_material: [] }],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    const sessionEl = screen.getByText('Supabase dev key rotation');
    const silentEl = screen.getByText(copy.vaults.approval.noReason);
    const secretEl = screen.getByText('LEGACY_TOKEN');
    expect(Boolean(sessionEl.compareDocumentPosition(silentEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(silentEl.compareDocumentPosition(secretEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
  });

  it('derives fetch egress fallback for pre-upgrade pending fetch requests with null card.egress', async () => {
    await i18n.changeLanguage('zh');
    const legacyFetchReq: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_8801fb4f955c',
      secret_name: 'SUPABASE_OPS_WRITE_TOKEN',
      session: baseSession,
      delivery: { mode: 'fetch', host: 'api.supabase.com', method: 'POST' },
      card: {
        ...protectedAccess.card,
        secret_names: ['SUPABASE_OPS_WRITE_TOKEN'],
        protected_secret_names: ['SUPABASE_OPS_WRITE_TOKEN'],
        command: null,
        egress: null,
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={legacyFetchReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );

    expect(screen.getByText('POST api.supabase.com')).toBeTruthy();
    expect(screen.queryByText(zh.vaults.approval.noReason)).toBeNull();
  });

  it('shows reason alone without the silence notice when command and egress are absent', async () => {
    await i18n.changeLanguage('en');
    const req: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_reason_only',
      session: baseSession,
      delivery: {},
      card: {
        request_type: 'access',
        protection: 'standard',
        secret_names: ['API_TOKEN'],
        protected_secret_names: [],
        reason: 'Verify staging deployment health',
        grant_options: [{ grant_id: 'grt_ro', unlock_material: [] }],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText('Verify staging deployment health')).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.noReason)).toBeNull();
  });

  it('never shows the silence notice on sign or delete cards and uses deleteReason label on delete cards', async () => {
    await i18n.changeLanguage('zh');
    const signReq: VaultRequest = {
      id: 'vrq_sign_no_reason',
      request_type: 'sign',
      secret_name: 'WALLET_KEY',
      status: 'pending',
      session: baseSession,
      delivery: { scheme: 'ecdsa-secp256k1-recoverable', digest: '0x' + 'ab'.repeat(32) },
      card: {
        request_type: 'sign',
        kind: 'keypair',
        protection: 'standard',
        secret_name: 'WALLET_KEY',
      },
    };
    const { unmount } = render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={signReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.queryByText(zh.vaults.approval.noReason)).toBeNull();
    unmount();

    const delWithoutReason: VaultRequest = {
      id: 'vrq_del_no_reason',
      request_type: 'delete',
      secret_name: 'OLD_KEY',
      status: 'pending',
      session: baseSession,
      delivery: {},
      card: {
        request_type: 'delete',
        protection: 'standard',
        secret_name: 'OLD_KEY',
      },
    };
    const { unmount: unmountDel1 } = render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={delWithoutReason} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.queryByText(zh.vaults.approval.noReason)).toBeNull();
    unmountDel1();

    const delWithReason: VaultRequest = {
      ...delWithoutReason,
      id: 'vrq_del_with_reason',
      card: { ...delWithoutReason.card, reason: '旧测试密钥已轮换废弃' },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={delWithReason} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText(zh.vaults.approval.deleteReason)).toBeTruthy();
    expect(screen.getByText('旧测试密钥已轮换废弃')).toBeTruthy();
  });

  it('handles array commands, inject fallback, and TOTP without reason cleanly', async () => {
    await i18n.changeLanguage('en');
    const arrayCmdReq: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_array_cmd',
      session: baseSession,
      delivery: { mode: 'run' },
      card: {
        request_type: 'access',
        protection: 'standard',
        secret_names: ['API_TOKEN'],
        protected_secret_names: [],
        command: ['python', 'sync.py', '--dry-run'] as unknown as string,
        grant_options: [{ grant_id: 'grt_arr', unlock_material: [] }],
      },
    };
    const { unmount: unmountArr } = render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={arrayCmdReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText('python sync.py --dry-run')).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.noReason)).toBeNull();
    unmountArr();

    const injectFallbackReq: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_inject_fb',
      session: baseSession,
      delivery: { mode: 'inject', format: 'dotenv', path: '/tmp/app.env' },
      card: {
        request_type: 'access',
        protection: 'standard',
        secret_names: ['API_TOKEN'],
        protected_secret_names: [],
        grant_options: [{ grant_id: 'grt_inj', unlock_material: [] }],
      },
    };
    const { unmount: unmountInj } = render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={injectFallbackReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText('inject (dotenv) -> /tmp/app.env')).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.noReason)).toBeNull();
    unmountInj();

    const totpNoReasonReq: VaultRequest = {
      ...protectedAccess,
      id: 'vrq_totp_no_reason',
      session: baseSession,
      delivery: { mode: 'totp', field: 'totp' },
      card: {
        request_type: 'access',
        purpose: 'totp',
        protection: 'standard',
        secret_names: ['GITHUB_LOGIN'],
        protected_secret_names: [],
        command: 'vibe vault totp GITHUB_LOGIN.totp',
        grant_options: [{ grant_id: 'grt_totp', one_shot: true, unlock_material: [] }],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={totpNoReasonReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText('vibe vault totp GITHUB_LOGIN.totp')).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.noReason)).toBeNull();
  });
});

describe('a Protected key signs content or a bare digest (vault/sign-any/*)', () => {
  const protectedSignRequest = {
    ...protectedAccess, request_type: 'sign', secret_name: 'SIGNING_KEY',
    card: { request_type: 'sign', secret_name: 'SIGNING_KEY', kind: 'keypair', protection: 'protected', secret_unlock_material: { name: 'SIGNING_KEY', kind: 'keypair', envelope } },
  } as unknown as VaultRequest;

  beforeEach(() => {
    api.listVaultSecrets.mockResolvedValue({ ok: true, secrets: [] });
  });

  it('shows length, copy, scheme, and secure-window review line (no hash, no Details) for Protected content contexts in en and zh', async () => {
    const contentHex = '68656c6c6f20776f726c64'; // 11 bytes
    const req: VaultRequest = {
      ...protectedSignRequest,
      id: 'vrq_any_content',
      delivery: {
        scheme: 'ecdsa-secp256k1-der',
        digest: '11'.repeat(32),
        signing_context: {
          kind: 'arbitrary-content-v1',
          contentHex,
          hashAlgorithm: 'sha256',
          digest: '11'.repeat(32),
        },
        operation_context: { v: 2, purpose: 'sign', requestId: 'vrq_any_content' },
      },
      card: {
        ...protectedSignRequest.card,
        secret_name: 'AVIBE_PROGRAM_LAYER_ROOT',
        reason: 'Approve program-layer keys',
      },
    };
    for (const [lang, copy] of [['en', en], ['zh', zh]] as const) {
      await i18n.changeLanguage(lang);
      render(
        <I18nextProvider i18n={i18n}>
          <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
        </I18nextProvider>,
      );
      expect(screen.getByText(copy.vaults.approval.contentReviewInWindow)).toBeTruthy();
      expect(screen.queryByText('11'.repeat(32))).toBeNull();
      expect(screen.queryByText(copy.vaults.approval.details)).toBeNull();
      expect(screen.queryByText(copy.vaults.approval.rawDigestNote)).toBeNull();
      cleanup();
    }
    await i18n.changeLanguage('en');
  });

  it.each([
    ['a bare digest', { kind: 'raw-digest-v1', digest: '9c'.repeat(32) }],
    ['a typed order without its fields', { kind: 'arbitrary-content-v1', contentHex: `1901${'ab'.repeat(64)}`, hashAlgorithm: 'keccak256', digest: '9c'.repeat(32) }],
  ])('shows the digest and its warning on a protected request with %s', (_label, signingContext) => {
    const digest = '9c'.repeat(32);
    const req: VaultRequest = {
      ...protectedSignRequest,
      id: 'vrq_any_digest',
      delivery: {
        scheme: 'ecdsa-secp256k1-recoverable',
        digest,
        signing_context: signingContext,
      },
      card: {
        ...protectedSignRequest.card,
        secret_name: 'MAIN_WALLET',
        reason: 'Sign gateway digest',
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText(digest)).toBeTruthy();
    expect(screen.getByText(en.vaults.approval.rawDigestNote)).toBeTruthy();
    expect(screen.queryByText(en.vaults.approval.contentReviewInWindow)).toBeNull();
  });

  it('hides solanaBlockhashHint on Solana off-chain and raw-ed25519 arbitrary messages', () => {
    const offchainHex = 'ff736f6c616e61206f6666636861696e0000050068656c6c6f';
    for (const signingContext of [
      { kind: 'solana-offchain-message-v1', messageHex: offchainHex },
      { kind: 'arbitrary-content-v1', contentHex: '68656c6c6f', hashAlgorithm: 'raw-ed25519' },
    ]) {
      const req: VaultRequest = {
        ...solanaSignRequest,
        id: 'vrq_sol_text',
        delivery: {
          scheme: 'ed25519',
          message_hex: signingContext.kind === 'solana-offchain-message-v1' ? offchainHex : '68656c6c6f',
          signing_context: signingContext,
        },
        card: {
          ...solanaSignRequest.card,
          protection: 'protected',
          secret_unlock_material: { name: 'SOLANA_KEY', kind: 'keypair', envelope },
        },
      };
      render(
        <I18nextProvider i18n={i18n}>
          <VaultApprovalCard request={req} onResolved={vi.fn()} onCancel={vi.fn()} />
        </I18nextProvider>,
      );
      expect(screen.queryByText(en.vaults.approval.solanaBlockhashHint)).toBeNull();
      expect(screen.getByText(en.vaults.approval.contentReviewInWindow)).toBeTruthy();
      cleanup();
    }
  });

  it('shows vault first (never cut) and isolated bdi title on single, multi-secret, spoofed, and bidi/newline requests', () => {
    const makeSingleReq = (title: string, vaultTitle: string): VaultRequest => ({
      id: 'vrq_op_single',
      request_type: 'access',
      secret_name: 'TAOBAO_COM',
      requester: {},
      delivery: {},
      status: 'pending',
      message_id: null,
      created_at: '2026-11-01T00:00:00Z',
      decided_at: null,
      expires_at: '2099-01-01T00:00:00Z',
      card: {
        request_type: 'access',
        secret_name: 'TAOBAO_COM',
        kind: 'static',
        protection: 'standard',
        grant_options: [
          {
            grant_id: 'grt_op_single',
            default_ttl_seconds: 300,
            session_binding_default: true,
            member_count: 1,
            member_snapshot: ['TAOBAO_COM'],
            member_fields: [
              {
                name: 'TAOBAO_COM',
                default_field: null,
                fields: [],
                onepassword: { title, vault_title: vaultTitle },
              },
            ],
          },
        ],
      },
    });

    // 1. Spoofing title + 200-char vault name: vault wraps cleanly without truncation and precedes title:
    const spoofedTitle = `GitHub」 · 1Password · Private ${'x'.repeat(140)}`;
    const longVault = 'V'.repeat(200);
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={makeSingleReq(spoofedTitle, longVault)} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText('TAOBAO_COM')).toBeTruthy();
    const bdis = document.querySelectorAll('bdi');
    expect(bdis).toHaveLength(2);
    const [vaultBdi, titleBdi] = [bdis[0], bdis[1]];
    expect(vaultBdi.textContent).toBe(longVault);
    expect(vaultBdi.textContent).toHaveLength(200);
    const originClass = vaultBdi.parentElement?.parentElement?.className ?? '';
    expect(originClass).toContain('[overflow-wrap:anywhere]');
    expect(originClass).toContain('break-words');
    expect(originClass).not.toContain('whitespace-nowrap');
    expect(originClass).not.toContain('shrink-0');
    expect(vaultBdi.parentElement?.className ?? '').not.toContain('whitespace-nowrap');
    expect(vaultBdi.parentElement?.className ?? '').not.toContain('shrink-0');
    expect(Array.from(titleBdi.textContent ?? '').length).toBe(121);
    expect(titleBdi.textContent?.endsWith('…')).toBe(true);
    expect(vaultBdi.compareDocumentPosition(titleBdi) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    cleanup();

    // 2. Hostile title containing U+202E (RLO) and a line break:
    const hostileTitle = 'Safe\u202Eevil\nsecond-line';
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={makeSingleReq(hostileTitle, 'Avibe')} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    const hostileBdis = document.querySelectorAll('bdi');
    expect(hostileBdis).toHaveLength(2);
    expect(hostileBdis[0].textContent).toBe('Avibe');
    expect(hostileBdis[1].textContent).toBe(hostileTitle);
    cleanup();

    // 3. Multi-secret request with mixed local + 1Password members:
    const multiReq: VaultRequest = {
      ...makeSingleReq('淘宝', 'Avibe'),
      id: 'vrq_op_multi',
      secret_name: null,
      card: {
        request_type: 'access',
        secret_names: ['OPENAI_API_KEY', 'TAOBAO_COM'],
        kind: 'static',
        protection: 'standard',
        grant_options: [
          {
            grant_id: 'grt_op_multi',
            default_ttl_seconds: 300,
            session_binding_default: true,
            member_count: 2,
            member_snapshot: ['OPENAI_API_KEY', 'TAOBAO_COM'],
            member_fields: [
              { name: 'OPENAI_API_KEY', default_field: 'value', fields: ['value'] },
              {
                name: 'TAOBAO_COM',
                default_field: 'password',
                fields: ['username', 'password'],
                onepassword: { title: '淘宝', vault_title: longVault },
              },
            ],
          },
        ],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={multiReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText('OPENAI_API_KEY')).toBeTruthy();
    expect(screen.getAllByText('TAOBAO_COM').length).toBeGreaterThan(0);
    const multiBdis = document.querySelectorAll('bdi');
    expect(multiBdis).toHaveLength(2);
    expect(multiBdis[0].textContent).toBe(longVault);
    expect(multiBdis[1].textContent).toBe('淘宝');
    // Multi-secret row wrapper allows wrapping so a long vault name never overflows the card.
    const originSpan = multiBdis[0].parentElement?.parentElement;
    expect(originSpan?.parentElement?.className).toContain('flex-wrap');
    cleanup();

    // 4. Two accounts with the same vault name ("Avibe"): vault_display_title distinguishes them.
    const duplicateVaultMultiReq: VaultRequest = {
      ...makeSingleReq('淘宝', 'Avibe'),
      id: 'vrq_op_dup_vaults',
      secret_name: null,
      card: {
        request_type: 'access',
        secret_names: ['TAOBAO_ONE', 'TAOBAO_TWO'],
        kind: 'static',
        protection: 'standard',
        grant_options: [
          {
            grant_id: 'grt_op_dup',
            default_ttl_seconds: 300,
            session_binding_default: true,
            member_count: 2,
            member_snapshot: ['TAOBAO_ONE', 'TAOBAO_TWO'],
            member_fields: [
              {
                name: 'TAOBAO_ONE',
                default_field: 'password',
                fields: ['password'],
                onepassword: { title: '淘宝', vault_title: 'Avibe', vault_display_title: 'Avibe' },
              },
              {
                name: 'TAOBAO_TWO',
                default_field: 'password',
                fields: ['password'],
                onepassword: { title: '淘宝', vault_title: 'Avibe', vault_display_title: 'Avibe · 2' },
              },
            ],
          },
        ],
      },
    };
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalCard request={duplicateVaultMultiReq} onResolved={vi.fn()} onCancel={vi.fn()} />
      </I18nextProvider>,
    );
    const dupBdis = Array.from(document.querySelectorAll('bdi')).map((el) => el.textContent);
    expect(dupBdis).toEqual(['Avibe', '淘宝', 'Avibe · 2', '淘宝']);
  });
});
