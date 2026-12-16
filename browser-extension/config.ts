import type { AccountConfig } from './lib/account';

declare const __AVIBE_POPUP_FIXTURE_ORIGIN__: string | null;
declare const __AVIBE_ENCRYPTED_FIXTURE__: (AccountConfig & { pageOrigin: string }) | null;
export const fixtureOrigin = __AVIBE_POPUP_FIXTURE_ORIGIN__;
export const encryptedFixture = __AVIBE_ENCRYPTED_FIXTURE__;
