import type { AppLanguage } from '@/i18n/options';

/**
 * avibe.bot's Account security page: where an account turns on two-step verification and sets
 * or changes its password. Both apps open it outside themselves (iPhone: Safari; Desktop: the
 * default browser).
 */
export const ACCOUNT_SECURITY_URL = 'https://avibe.bot/app/account/security';

/**
 * avibe.bot's Terms of Use and Privacy Policy pages, pinned to the App's language so a browser
 * that remembers the other language still opens the page in the language the user is reading.
 */
export const legalDocumentUrl = (document: 'terms' | 'privacy', lang: AppLanguage): string =>
  `https://avibe.bot/${document}?lang=${lang}`;
