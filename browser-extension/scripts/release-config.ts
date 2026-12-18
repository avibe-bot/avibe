import { createPublicKey } from 'node:crypto';
import { httpsOrigin } from '../lib/manifest-trust';
import { manifestRootsForBuild } from './manifest-roots';

export function releaseConfigForBuild(environment: NodeJS.ProcessEnv, mode: string) {
  const draft = mode === 'store-draft';
  if (mode !== 'production' && mode !== 'staging' && !draft) {
    throw new Error('Use the production, staging, or store-draft browser build');
  }
  const staging = mode === 'staging';
  const prefix = staging ? 'AVIBE_STAGING' : 'AVIBE_PRODUCTION';
  const roots = manifestRootsForBuild(environment, mode);
  const trackedOrigin = staging ? 'https://dev.avibe.tech' : 'https://avibe.bot';
  const origin = staging && environment.AVIBE_STAGING_ACCOUNT_ORIGIN !== undefined
    ? httpsOrigin(environment.AVIBE_STAGING_ACCOUNT_ORIGIN) : trackedOrigin;
  if (origin !== trackedOrigin && new URL(origin).hostname !== '127.0.0.1') {
    throw new Error('AVIBE_STAGING_ACCOUNT_ORIGIN must be the staging service or HTTPS loopback');
  }
  const clientId = environment[`${prefix}_OAUTH_CLIENT_ID`];
  if (!clientId || !/^[A-Za-z0-9._-]{1,100}$/.test(clientId)) {
    throw new Error(`Configure ${prefix}_OAUTH_CLIENT_ID to match the account service`);
  }
  const key = draft ? undefined : environment[`${prefix}_CHROME_PUBLIC_KEY`];
  if (draft && environment.AVIBE_PRODUCTION_CHROME_PUBLIC_KEY !== undefined) {
    throw new Error('Use the production browser build once you have the store public key');
  }
  try {
    if (!draft) {
      if (!key || !/^[A-Za-z0-9+/]+={0,2}$/.test(key)) throw new Error();
      const der = Buffer.from(key, 'base64');
      const publicKey = createPublicKey({ key: der, type: 'spki', format: 'der' });
      if (der.toString('base64') !== key || publicKey.asymmetricKeyType !== 'rsa' ||
          !publicKey.export({ type: 'spki', format: 'der' }).equals(der)) throw new Error();
    }
  } catch {
    throw new Error(`Configure ${prefix}_CHROME_PUBLIC_KEY with the base64 DER public key for the Chrome extension ID`);
  }
  return { account: { origin, clientId }, instanceDomain: staging ? 'avibe.tech' : 'avibe.bot', roots, key };
}
