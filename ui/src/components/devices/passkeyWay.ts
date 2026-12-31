// The passkey as third way in (docs/plans/new-device-sign-in.md, Part 3): what the pages here share about going to
// confirm.avibe.bot and coming back.
import type { TFunction } from 'i18next';

import { isStandalonePwa } from '@/lib/platform';
import { vaultPasskeyPlaceName } from '@/lib/vaultPasskeys';

/** Still here then, the page there did not open: a browser would have left, and the iPhone App keeps this page. */
export const LEAVES_WITHIN_MS = 12_000;
const NEXT_KEY = 'avibe-new-device-next';

/** Whether this place can open that page and come back. The iPhone App says so itself; a page on the home screen has not been tried. */
export function opensConfirmPage(): boolean {
  if (window.avibeNative) return (window.avibeNative.capabilities.newDevicePasskey ?? 0) >= 1;
  return !isStandalonePwa();
}

/** Where this device wanted to go: the way over that page carries nothing of it. */
export function keepNext(next: string): void {
  try {
    window.sessionStorage.setItem(NEXT_KEY, next);
  } catch { /* Then it opens at the start. */ }
}

export function wantedNext(): string {
  const asked = new URLSearchParams(window.location.search).get('next');
  if (asked) return asked;
  try {
    return window.sessionStorage.getItem(NEXT_KEY) ?? '/';
  } catch {
    return '/';
  }
}

/** What the page there brought back behind the `#`, or null. It decides nothing here: this Avibe judges it. */
export function readAnswer(hash: string): Record<string, unknown> | null {
  try {
    const bytes = Uint8Array.from(atob(hash.replace(/^#/, '').replaceAll('-', '+').replaceAll('_', '/')), (each) => each.charCodeAt(0));
    const answer: unknown = JSON.parse(new TextDecoder().decode(bytes));
    return answer && typeof answer === 'object' && !Array.isArray(answer) ? answer as Record<string, unknown> : null;
  } catch {
    return null;
  }
}

/** Only to the one page: whatever else an answer might say. */
export function goConfirm(url: unknown, open: (url: string) => void = (to) => window.location.assign(to)): void {
  if (typeof url !== 'string' || !url.startsWith('https://confirm.avibe.bot/#')) throw new Error('confirm page: unknown address');
  open(url);
}

/** A key as it is spoken of: who keeps it, as the key itself says, else the browser it was made in. */
export const passkeyName = (t: TFunction, keeper: unknown, madeOn?: unknown): string =>
  vaultPasskeyPlaceName(typeof keeper === 'string' ? keeper : null, t) || (typeof madeOn === 'string' && madeOn) || t('devices.guard.wait.passkey');
