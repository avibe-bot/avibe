// The passkeys of one synthetic vault, and the approval they answer, for vault/two-passkeys and
// vault/two-passkeys-window: a first passkey from before Avibe recorded where one is stored, and a second in
// 1Password. The vault itself, for the page's frames, is two-passkeys-fixtures.ts.
import { APPLE_PASSWORDS, type VaultKey } from '../../kit/vault-keys';
import { DESIGN_NOW } from '../../shell/clock';

export const PROTECTED_COUNT = 19;
export const SECRET_NAME = 'STRIPE_LIVE_KEY';
export const SESSION_TITLE = '月底对账';
export const COMMAND = 'python scripts/settle_payouts.py --month 2026-10';

const now = new Date(DESIGN_NOW).toISOString();

/** Its name on screen, 「12 月 27 日建的通行密钥」, is this date in the reader's language, never a string. */
const FIRST_CREATED = '2025-12-27T08:00:00Z';

export const first: VaultKey = { id: 'first', createdAt: FIRST_CREATED, last: { kind: 'used', at: now } };
/** The first one, when Avibe recorded that it is in Apple Passwords. */
export const firstInApple: VaultKey = { ...first, place: APPLE_PASSWORDS };
/** The first one, when its store did not say who it is: recorded as unknown, not as missing. */
export const firstUnplaced: VaultKey = { ...first, place: null };
export const second: VaultKey = { id: 'second', place: '1Password', createdAt: '2026-01-04T08:00:00Z', last: { kind: 'verified', at: '2026-03-12T08:00:00Z' } };
export const secondJustNow: VaultKey = { ...second, createdAt: now, last: { kind: 'verified', at: now } };
/** In Apple Passwords, beside a first one without a record, after its owner said the first is elsewhere. */
export const secondInApple: VaultKey = { ...secondJustNow, place: APPLE_PASSWORDS };
/** Its store did not say. Added the day after the first, so its name reads 「12 月 28 日建的通行密钥」. */
export const secondUnplaced: VaultKey = { ...secondJustNow, place: null, createdAt: new Date(2025, 11, 28, 14, 20).toISOString() };
/** The first one, had it been created that same day: both names then carry the time. */
export const firstSameDay: VaultKey = { ...first, createdAt: new Date(2025, 11, 28, 9, 5).toISOString() };
export const secondInUse: VaultKey = { ...second, last: { kind: 'used', at: now } };
export const firstDead: VaultKey = { ...first, fault: { kind: 'dead', since: now } };
export const firstDrifted: VaultKey = { ...first, fault: { kind: 'drifted', since: now } };
/** What replaced the first one. */
export const replacement: VaultKey = { id: 'third', place: APPLE_PASSWORDS, createdAt: now, last: { kind: 'verified', at: now } };
