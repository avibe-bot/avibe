import { describe, expect, it } from 'vitest';
import { manifestRootsForBuild } from '../scripts/manifest-roots';

const active = Buffer.alloc(32, 7).toString('base64url');
const standby = Buffer.alloc(32, 11).toString('base64url');
const production = {
  AVIBE_PRODUCTION_MANIFEST_ACTIVE_KID: 'production-active-fixture',
  AVIBE_PRODUCTION_MANIFEST_ACTIVE_PUBLIC_KEY: active,
  AVIBE_PRODUCTION_MANIFEST_STANDBY_KID: 'production-standby-fixture',
  AVIBE_PRODUCTION_MANIFEST_STANDBY_PUBLIC_KEY: standby,
};

describe('packaged manifest roots', () => {
  it('requires a complete production override and does not source roots from the encrypted fixture', () => {
    expect(manifestRootsForBuild({
      AVIBE_LINK_FIXTURE_MANIFEST_ROOT: active,
    }, 'production')).toEqual(manifestRootsForBuild({}, 'production'));
    expect(() => manifestRootsForBuild({
      ...production, AVIBE_PRODUCTION_MANIFEST_STANDBY_PUBLIC_KEY: undefined,
    }, 'production')).toThrow('AVIBE_PRODUCTION_MANIFEST_STANDBY');
  });

  it('separates production and staging build inputs', () => {
    expect(manifestRootsForBuild(production, 'production')).toEqual({
      'production-active-fixture': active, 'production-standby-fixture': standby,
    });
    expect(() => manifestRootsForBuild(production, 'staging')).toThrow('AVIBE_STAGING_MANIFEST_ACTIVE');
    expect(manifestRootsForBuild({
      ...production,
      AVIBE_STAGING_MANIFEST_ACTIVE_KID: 'staging-active-fixture',
      AVIBE_STAGING_MANIFEST_ACTIVE_PUBLIC_KEY: standby,
      AVIBE_STAGING_MANIFEST_STANDBY_KID: 'staging-standby-fixture',
      AVIBE_STAGING_MANIFEST_STANDBY_PUBLIC_KEY: active,
    }, 'staging')).toEqual({
      'staging-active-fixture': standby, 'staging-standby-fixture': active,
    });
  });

  it.each([
    { AVIBE_PRODUCTION_MANIFEST_STANDBY_KID: production.AVIBE_PRODUCTION_MANIFEST_ACTIVE_KID },
    { AVIBE_PRODUCTION_MANIFEST_STANDBY_PUBLIC_KEY: active },
  ])('rejects duplicate trust roots', (duplicate) => {
    expect(() => manifestRootsForBuild({ ...production, ...duplicate }, 'production')).toThrow('two distinct');
  });
});
