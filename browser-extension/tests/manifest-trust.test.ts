import { describe, expect, it } from 'vitest';
import { base64url, utf8 } from '../lib/encoding';
import { matchesPin, verifyManifest } from '../lib/manifest-trust';

const authority = { issuer: 'https://account.example', clientId: 'browser', accountId: 'account', keyId: 'test' };
const keys = await crypto.subtle.generateKey('Ed25519', false, ['sign', 'verify']);
const entry = {
  instance_id: 'instance', binding_id: 'binding', key_version: 1, origin: 'https://instance.example',
  public_key: base64url(new Uint8Array(32).fill(1)),
};

async function signedEntry(candidate?: unknown, time = 110) {
  const header = { typ: 'avibe-browser-manifest+jwt', alg: 'EdDSA', kid: authority.keyId };
  const manifest = {
    v: 1, iss: authority.issuer, aud: authority.clientId, sub: authority.accountId, iat: 100, exp: 200,
    instances: [{ ...entry, ...(candidate === undefined ? {} : { local_candidate: candidate }) }],
  };
  const data = [header, manifest].map((part) => base64url(utf8.encode(JSON.stringify(part)))).join('.');
  const signature = await crypto.subtle.sign('Ed25519', keys.privateKey, utf8.encode(data));
  return verifyManifest(`${data}.${base64url(new Uint8Array(signature))}`, { ...authority, root: keys.publicKey }, time);
}

describe('signed loopback candidates', () => {
  it('keeps routing hints separate from the instance identity', async () => {
    const previous = (await signedEntry()).instances.get(entry.instance_id)!;
    const next = (await signedEntry({ port: 49152, exp: 150 })).instances.get(entry.instance_id)!;
    expect(next.localCandidate).toEqual({ port: 49152, expires: 150 });
    expect(matchesPin(previous, next)).toBe(true);
    expect((await signedEntry({ port: 49152, exp: 150 }, 150)).instances.get(entry.instance_id)?.localCandidate).toBeUndefined();
  });

  it.each([
    { port: 80, exp: 150 }, { port: 65536, exp: 150 }, { port: 49152, exp: 201 },
    { port: 49152, exp: 150, origin: 'http://remote.example:49152' },
  ])('rejects invalid signed candidates %j', async (candidate) => {
    await expect(signedEntry(candidate)).rejects.toThrow();
  });
});
