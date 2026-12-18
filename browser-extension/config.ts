import type { AccountConfig } from './lib/account';

declare const __AVIBE_POPUP_FIXTURE_ORIGIN__: string | null;
declare const __AVIBE_ENCRYPTED_FIXTURE__: (AccountConfig & { pageOrigin: string }) | null;
declare const __AVIBE_BROWSER_RELEASE__: { account: AccountConfig; instanceDomain: string } | null;
export const fixtureOrigin = __AVIBE_POPUP_FIXTURE_ORIGIN__;
export const encryptedFixture = __AVIBE_ENCRYPTED_FIXTURE__;
export const browserRelease = __AVIBE_BROWSER_RELEASE__;
