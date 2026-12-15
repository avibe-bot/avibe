import { describe, expect, it } from 'vitest';
import type { VaultSecret } from '../context/ApiContext';
import { matchesVaultQuery, vaultSearchTerms } from './vaultSearch';

// The list endpoint carries public metadata only. A future response extension
// must not silently make values or unrelated policy properties searchable.
const secret: VaultSecret = {
  name: 'STRIPE_TOKEN', description: '支付 release automation',
  tags: ['production', 'skill:billing-release'], kind: 'static', protection: 'protected',
  signer_kind: null, source: 'user',
  policy: { allowed_hosts: ['api.stripe.com'], auth: { type: 'header', name: 'X-API-Key' } },
  signing_addresses: { eth: '0xABC123' },
  last_used_at: null, use_count: 0, created_at: '', updated_at: '',
};

describe('Vault metadata search (literal, case-insensitive AND)', () => {
  it.each([
    ['', true], ['  \t\n', true], ['StRiPe', true],
    ['\tSTRIPE\nPRODUCTION  ', true], ['stripe missing', false],
    ['支付 automation', true], ['billing-release api.stripe.com', true],
    ['header x-api-key', true], ['protected static', true],
    ['保护档 静态值', true], ['0xabc123', true],
    ['standard', false], ['skill:', false], ['.*', false],
  ])('query %j matches = %s', (query, expected) => {
    expect(matchesVaultQuery(secret, vaultSearchTerms(query), ['保护档', '静态值'])).toBe(expected);
  });

  it('searches raw and localized signing metadata', () => {
    const keypair = { ...secret, kind: 'keypair', signer_kind: 'secp256k1', protection: 'standard' };
    expect(matchesVaultQuery(keypair, vaultSearchTerms('keypair secp256k1 签名密钥 标准档'), ['签名密钥', '标准档'])).toBe(true);
  });

  it('matches only server-offered Bitcoin addresses on ordinary signing keys', () => {
    const signing_addresses = {
      eth: '0xABC123',
      btc_taproot: 'bc1pkeytaproot',
      btc_segwit: 'bc1qkeysegwit',
      btc_legacy: '1KeyLegacy',
      solana: 'SolKey1',
    };
    const allOffered = { ...secret, kind: 'keypair', signing_addresses, bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'] as const };
    for (const term of ['0xabc123', 'bc1pkeytaproot', 'bc1qkeysegwit', '1keylegacy', 'solkey1']) {
      expect(matchesVaultQuery(allOffered as unknown as VaultSecret, [term], [])).toBe(true);
    }
    for (const restricted of [
      { ...secret, kind: 'keypair', signing_addresses, bitcoin_address_types: ['p2tr'] as const },
      { ...secret, kind: 'keypair', signing_addresses },
    ]) {
      expect(matchesVaultQuery(restricted as unknown as VaultSecret, ['bc1pkeytaproot'], [])).toBe(true);
      expect(matchesVaultQuery(restricted as unknown as VaultSecret, ['0xabc123'], [])).toBe(true);
      expect(matchesVaultQuery(restricted as unknown as VaultSecret, ['solkey1'], [])).toBe(true);
      expect(matchesVaultQuery(restricted as unknown as VaultSecret, ['bc1qkeysegwit'], [])).toBe(false);
      expect(matchesVaultQuery(restricted as unknown as VaultSecret, ['1keylegacy'], [])).toBe(false);
    }
  });

  it('searches field labels and value-free record references, including the default alias', () => {
    const login = { ...secret, name: 'GITHUB_LOGIN', default_field: 'password', fields: ['password', 'username'] };
    expect(matchesVaultQuery(login, vaultSearchTerms('password'), [])).toBe(true);
    expect(matchesVaultQuery(login, vaultSearchTerms('GITHUB_LOGIN.username'), [])).toBe(true);
    expect(matchesVaultQuery(login, vaultSearchTerms('GITHUB_LOGIN.password'), [])).toBe(true);
  });

  it.each(['hidden-value', 'auth-password', 'private-material', 'sealed-bytes', 'policy-value', 'secret-value'])('never searches %s', (query) => {
    const extended = {
      ...secret,
      value: 'hidden-value', private_key: 'private-material', ciphertext: 'sealed-bytes',
      default_field: 'password', fields: ['password'], fields_state: 'corrupt',
      envelope: { password: 'secret-value' }, field_values: { password: 'secret-value' },
      policy: { ...secret.policy, value: 'policy-value', auth: { type: 'header', name: 'X-API-Key', value: 'auth-password' } },
    };
    expect(matchesVaultQuery(extended, vaultSearchTerms(query), [])).toBe(false);
  });
});

describe('seed-phrase wallets', () => {
  it('finds a wallet by an enabled account name or any of its offered addresses, never unoffered BTC types', async () => {
    const { matchesVaultQuery } = await import('./vaultSearch');
    const wallet = {
      name: 'AGENT_WALLET', tags: [], kind: 'keypair', protection: 'standard', signer_kind: 'hd-seed', source: 'user', policy: {},
      last_used_at: null, use_count: 0, created_at: '', updated_at: '',
      accounts: [
        {
          account: 0, name: 'Main', eth: '0x111',
          btc_taproot: 'bc1pmain', btc_segwit: 'bc1qmain', btc_legacy: '1LegacyMain',
          bitcoin_address_types: ['p2pkh', 'p2wpkh', 'p2tr'],
          solana: 'Sol0', paths: { evm: '', bitcoin: '', solana: '' }, always_ask: false, last_signer: null,
        },
        {
          account: 1, name: 'Trading', eth: '0xAbC',
          btc_taproot: 'bc1pxyz', btc_segwit: 'bc1qunoffered', btc_legacy: '1Unoffered',
          solana: 'Sol9', paths: { evm: '', bitcoin: '', solana: '' }, always_ask: false, last_signer: null,
        },
      ],
    } as unknown as Parameters<typeof matchesVaultQuery>[0];
    for (const term of ['main', '0x111', 'bc1pmain', 'bc1qmain', '1legacymain', 'sol0', 'trading', '0xabc', 'bc1pxyz', 'sol9']) {
      expect(matchesVaultQuery(wallet, [term], [])).toBe(true);
    }
    for (const term of ['bc1qunoffered', '1unoffered', 'nothing']) {
      expect(matchesVaultQuery(wallet, [term], [])).toBe(false);
    }
  });
});
