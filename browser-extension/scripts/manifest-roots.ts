import { Buffer } from 'node:buffer';
import type { ManifestRoots } from '../lib/manifest-trust';

export function manifestRootsForBuild(
  environment: NodeJS.ProcessEnv,
  mode: string,
): ManifestRoots {
  const prefix = mode === 'staging' ? 'AVIBE_STAGING_MANIFEST' : 'AVIBE_PRODUCTION_MANIFEST';
  const read = (slot: 'ACTIVE' | 'STANDBY') => {
    const kid = environment[`${prefix}_${slot}_KID`];
    const publicKey = environment[`${prefix}_${slot}_PUBLIC_KEY`];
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
