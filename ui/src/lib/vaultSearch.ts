import type { VaultSecret } from '../context/ApiContext';
import { offeredBitcoinTypes } from './bitcoinAddressTypes';
import { partitionTags } from './vaultTags';
import { vaultDefaultField, vaultFieldNames } from './vaultFields';

/** Same term semantics as `vibe vault find`: literal, case-insensitive AND. */
export function vaultSearchTerms(query: string): string[] {
  return query.trim().toLowerCase().split(/\s+/).filter(Boolean);
}

/** Only explicitly public metadata belongs here, never an entire secret or policy. */
export function matchesVaultQuery(secret: VaultSecret, terms: readonly string[], labels: readonly string[]): boolean {
  const { tags, skills } = partitionTags(secret.tags);
  const auth = secret.policy.auth as { type?: unknown; name?: unknown } | undefined;
  const isOnePassword = secret.source === 'op-reference';
  const fields = isOnePassword ? (secret.fields ?? []) : vaultFieldNames(secret);
  const defaultField = isOnePassword ? (secret.default_field ?? '') : vaultDefaultField(secret);
  const recordRefs = fields.flatMap((field) => [`${secret.name}.${field}`, field === defaultField ? `${secret.name}.${defaultField}` : '']).filter(Boolean);
  const text = [
    secret.name, secret.description, secret.kind, secret.protection, secret.signer_kind,
    secret.onepassword?.title, secret.onepassword?.vault_title,
    ...fields, ...recordRefs, ...tags, ...skills, ...labels,
    ...(Array.isArray(secret.policy.allowed_hosts) ? secret.policy.allowed_hosts : []),
    auth?.type, auth?.name,
    ...(secret.signing_addresses
      ? (() => {
          const bitcoin = {
            p2tr: secret.signing_addresses.btc_taproot,
            p2wpkh: secret.signing_addresses.btc_segwit,
            p2pkh: secret.signing_addresses.btc_legacy,
          };
          const btcAddresses = offeredBitcoinTypes(secret.bitcoin_address_types ?? ['p2tr'], bitcoin).map((type) => bitcoin[type]);
          return [secret.signing_addresses.eth, ...btcAddresses, secret.signing_addresses.solana];
        })()
      : []),
    // A seed-phrase wallet is found by any enabled account's name or offered addresses.
    ...(secret.accounts ?? []).flatMap((account) => {
      const bitcoin = { p2tr: account.btc_taproot, p2wpkh: account.btc_segwit, p2pkh: account.btc_legacy };
      const btcAddresses = offeredBitcoinTypes(account.bitcoin_address_types ?? ['p2tr'], bitcoin).map((type) => bitcoin[type]);
      return [account.name, account.eth, ...btcAddresses, account.solana];
    }),
  ].filter((value): value is string => typeof value === 'string').join(' ').toLowerCase();
  return terms.every((term) => text.includes(term));
}
