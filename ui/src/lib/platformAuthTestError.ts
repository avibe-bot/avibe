import type { TFunction } from 'i18next';
import { ApiError } from '@/context/ApiContext';
import type { TranslationKey } from '@/i18n/types';

const AUTH_TEST_ERROR_KEYS: Record<string, TranslationKey> = {
  unauthorized: 'platform.validationErrors.invalidCredentials',
  invalid_auth: 'platform.validationErrors.invalidCredentials',
  not_authed: 'platform.validationErrors.invalidCredentials',
  token_revoked: 'platform.validationErrors.tokenExpiredOrRevoked',
  token_expired: 'platform.validationErrors.tokenExpiredOrRevoked',
  missing_scope: 'platform.validationErrors.missingScope',
  invalid_proxy: 'platform.validationErrors.invalidProxy',
  network: 'platform.validationErrors.network',
  invalid_response: 'platform.validationErrors.invalidResponse',
  service_unavailable: 'platform.validationErrors.serviceUnavailable',
  provider_error: 'platform.validationErrors.failed',
};

/**
 * Map a thrown transport/HTTP error from `/api/{slack,discord,telegram,lark}/auth_test`
 * to a fixed code so service outages are distinguished from credential rejections.
 */
export function authTestCatchErrorCode(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401 || err.status === 403) return 'unauthorized';
    if (err.status >= 400 && err.status < 500) return 'provider_error';
  }
  return 'service_unavailable';
}

/**
 * Map a fixed backend `/api/{slack,discord,telegram,lark}/auth_test` error code
 * to localized plain-language copy. Unknown or empty codes fall back to the
 * generic validation failure message and never expose the raw code.
 */
export function platformAuthTestErrorMessage(t: TFunction, code: unknown): string {
  const normalized = typeof code === 'string' ? code.trim() : '';
  const key =
    normalized && Object.prototype.hasOwnProperty.call(AUTH_TEST_ERROR_KEYS, normalized)
      ? AUTH_TEST_ERROR_KEYS[normalized]
      : 'platform.validationErrors.failed';
  return t(key);
}
