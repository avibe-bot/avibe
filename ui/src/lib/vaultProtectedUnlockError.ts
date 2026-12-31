import type { TFunction } from 'i18next';

/**
 * Map thrown codes / WebAuthn DOMExceptions to a friendly localized message.
 * `setup`: true when setting up a first passkey (where a new one can be saved elsewhere),
 * false when unlocking an existing vault.
 */
export function friendlyProtectedUnlockError(t: TFunction, raw: string, setup: boolean): string {
  if (raw === 'passkey_wrong_credential' || raw === 'passkey_uv_missing' || raw === 'passkey_prf_mismatch') {
    return t(`errors.${raw}`);
  }
  if (raw.includes('passkey-prf-unavailable') || raw.includes('passkey_prf_unavailable')) {
    return t(setup ? 'vaults.protectedUnlock.errors.prfUnavailable' : 'vaults.protectedUnlock.errors.prfUnavailableUnlock');
  }
  if (
    raw.includes('passkey-cancelled')
    || raw.includes('operation-cancelled')
    || raw.includes('NotAllowed')
    || raw.includes('AbortError')
  ) {
    return t('vaults.protectedUnlock.errors.cancelled');
  }
  if (raw.includes('passkey-not-configured')) return t('vaults.protectedUnlock.errors.noPasskey');
  if (raw.includes('vault-already-initialized')) return t('vaults.protectedUnlock.errors.alreadyInitialized');
  if (raw.includes('vmk-discovery-failed') || raw.includes('vault-not-setup')) {
    return t('vaults.protectedUnlock.errors.discoveryFailed');
  }
  // unwrapVmk throws when no copy decrypts -> wrong factor.
  if (raw.includes('decrypt') || raw.includes('No matching') || raw.includes('wrap')) {
    return t('vaults.protectedUnlock.errors.wrongFactor');
  }
  return raw;
}
