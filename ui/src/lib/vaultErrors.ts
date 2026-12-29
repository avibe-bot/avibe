import i18n, { type TFunction } from 'i18next';
import { errorMessage } from './errorMessage';
import {
  formatVaultPasskeyInText,
  formatVaultPasskeyQuoted,
  getCachedProtectedPasskeyKeySummaries,
  getProtectedVaultCopies,
} from './vaultPasskeys';

function extractFailedCopyIndices(error: unknown): number[] {
  if (typeof error !== 'object' || error === null) return [];
  const seen = new Set<number>();
  if ('driftedCopyIndices' in error && Array.isArray((error as { driftedCopyIndices?: unknown }).driftedCopyIndices)) {
    for (const item of (error as { driftedCopyIndices: unknown[] }).driftedCopyIndices) {
      if (typeof item === 'number' && Number.isInteger(item) && item >= 0) seen.add(item);
    }
  }
  const diag = 'diagnostics' in error ? (error as { diagnostics?: unknown }).diagnostics : undefined;
  if (typeof diag === 'object' && diag !== null) {
    const idx = (diag as { copy_index?: unknown }).copy_index;
    if (typeof idx === 'number' && Number.isInteger(idx) && idx >= 0) seen.add(idx);
  }
  return Array.from(seen).sort((a, b) => a - b);
}

/**
 * Use the same stable-code catalog as ApiContext's toast fallback, with Two-Passkeys-aware
 * wording for `passkey_prf_mismatch` returned by approve / view / sign popups:
 * - Both copies failed -> approved full reassurance (`noneOpenBothTitle` + `noneOpenBody` + `noneOpenKeepWarning`).
 * - 2-copy vault where 1 named copy failed -> already-approved `{{failed}}已打不开保护档，现在用{{other}}打开。`
 *   (`vaults.settings.passkey.notice.stoppedText`, using cached key names when the length guard matches),
 *   or approved unnamed fallback (`noneOpenOnlyTitle` + `failoverBody`) when key names aren't cached yet.
 * - 1-copy vault or unnamed mismatch -> existing `errors.passkey_prf_mismatch`.
 */
export function vaultErrorMessage(
  t: TFunction,
  error: unknown,
  fallback: string,
  language?: string,
): string {
  const message = errorMessage(error) ?? fallback;
  const code = typeof error === 'object' && error !== null && 'code' in error ? error.code : null;
  if (code === 'passkey_prf_mismatch') {
    const failedIndices = extractFailedCopyIndices(error);
    const copies = getProtectedVaultCopies();
    const lang = language || i18n.resolvedLanguage || i18n.language || 'en';
    const zh = lang.toLowerCase().startsWith('zh');
    if (failedIndices.length >= 2 || (copies.length >= 2 && failedIndices.length >= copies.length)) {
      const title = t('vaults.protectedUnlock.noneOpenBothTitle');
      const body = t('vaults.protectedUnlock.noneOpenBody');
      const keep = t('vaults.protectedUnlock.noneOpenKeepWarning');
      return zh ? `${title}。${body}${keep}` : `${title}. ${body} ${keep}`;
    }
    if (copies.length >= 2 && failedIndices.length === 1) {
      const failedIdx = failedIndices[0];
      const otherIdx = copies.find((copy) => copy.index !== failedIdx)?.index;
      const summaries = getCachedProtectedPasskeyKeySummaries(copies.length);
      if (summaries && otherIdx !== undefined && summaries[failedIdx] && summaries[otherIdx]) {
        const failed = formatVaultPasskeyQuoted(summaries[failedIdx], t, lang, summaries[otherIdx]);
        const other = formatVaultPasskeyInText(summaries[otherIdx], t, lang, summaries[failedIdx]);
        return t('vaults.settings.passkey.notice.stoppedText', { failed, other });
      }
      // Two-key vault where 1 copy failed but display names aren't cached yet: use the approved
      // unnamed two-key wording instead of telling the user to find another device.
      const title = t('vaults.protectedUnlock.noneOpenOnlyTitle');
      const body = t('vaults.protectedUnlock.failoverBody');
      return zh ? `${title}。${body}` : `${title}. ${body}`;
    }
  }
  if (code === 'passkey_unknown_store_unconfirmed' || code === 'passkey_legacy_apple_unconfirmed') {
    return t(`errors.${code}`, { defaultValue: fallback });
  }
  return typeof code === 'string' && code ? t(`errors.${code}`, { defaultValue: message }) : message;
}
