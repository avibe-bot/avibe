import { Buffer } from 'node:buffer';
import type { ManifestRoots } from '../lib/manifest-trust';

// Public trust anchors supplied by the production signing owner in issue #5788.
const productionRoots: NodeJS.ProcessEnv = {
  AVIBE_PRODUCTION_MANIFEST_ACTIVE_KID: 'prod-20261218-active',
  AVIBE_PRODUCTION_MANIFEST_ACTIVE_PUBLIC_KEY: 'MOApnciUBVGzVgFfcO95gkpSAwfrtxCmxnNrPBfIghY',
  AVIBE_PRODUCTION_MANIFEST_STANDBY_KID: 'prod-20261218-standby',
  AVIBE_PRODUCTION_MANIFEST_STANDBY_PUBLIC_KEY: 'yoHMa8rodrP093la_hESdwh3PNljQvv1i1HH9R4kxr0',
};

export function manifestRootsForBuild(
  environment: NodeJS.ProcessEnv,
  mode: string,
): ManifestRoots {
  const prefix = mode === 'staging' ? 'AVIBE_STAGING_MANIFEST' : 'AVIBE_PRODUCTION_MANIFEST';
  const input = mode === 'staging' || Object.keys(productionRoots).some((name) => environment[name] !== undefined)
    ? environment : productionRoots;
  const read = (slot: 'ACTIVE' | 'STANDBY') => {
    const kid = input[`${prefix}_${slot}_KID`];
    const publicKey = input[`${prefix}_${slot}_PUBLIC_KEY`];
    if (!kid || !/^[A-Za-z0-9._-]{1,100}$/.test(kid) || !publicKey ||
        !/^[A-Za-z0-9_-]{43}$/.test(publicKey) || Buffer.from(publicKey, 'base64url').toString('base64url') !== publicKey) {
      throw new Error(`Configure ${prefix}_${slot}_KID and ${prefix}_${slot}_PUBLIC_KEY for this build`);
    }
    return { kid, publicKey };
  };
  const active = read('ACTIVE');
  const standby = read('STANDBY');
  if (active.kid === standby.kid || active.publicKey === standby.publicKey) {
    throw new Error(`${prefix} requires two distinct key IDs and public keys`);
  }
  return { [active.kid]: active.publicKey, [standby.kid]: standby.publicKey };
}
