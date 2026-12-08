import type { VaultRequest, VaultSecret } from '@/context/ApiContext';

/** Default lifetime in minutes for `vibe vault request NAME --temp` when omitted. */
export const DEFAULT_TEMPORARY_VAULT_MINUTES = 15;

export function isTemporaryVaultRequest(request: VaultRequest | null | undefined): boolean {
  return request?.temporary === true;
}

export function temporaryVaultRequestMinutes(request: VaultRequest | null | undefined): number {
  const minutes = request?.temporary_minutes;
  return typeof minutes === 'number' && Number.isFinite(minutes) && minutes > 0
    ? Math.round(minutes)
    : DEFAULT_TEMPORARY_VAULT_MINUTES;
}

export function isTemporaryVaultSecret(secret: VaultSecret | null | undefined): boolean {
  return secret?.temporary === true;
}
