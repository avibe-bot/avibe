import type { TFunction } from 'i18next';

import type { VaultPasskeyResetResult } from '@/context/ApiContext';
import { vaultErrorMessage } from './vaultErrors';

const REFRESH_ERROR_CODES = new Set([
  'vault_passkey_reset_protected_items_exist',
  'vault_passkey_reset_conversion_in_flight',
  'vault_passkey_not_configured',
]);

export function shouldRefreshPasskeyAfterResetError(code: unknown): boolean {
  return typeof code === 'string' && REFRESH_ERROR_CODES.has(code);
}

export function passkeyResetFailureMessage(
  t: TFunction,
  resultOrError: VaultPasskeyResetResult | unknown,
): string {
  const fallback = t('vaults.settings.passkey.resetDialog.failed');
  if (typeof resultOrError === 'object' && resultOrError !== null && 'ok' in resultOrError) {
    const res = resultOrError as VaultPasskeyResetResult;
    if (res.message) return res.message;
    if (res.code) return vaultErrorMessage(t, { code: res.code, message: fallback }, fallback);
    return fallback;
  }
  return vaultErrorMessage(t, resultOrError, fallback);
}
