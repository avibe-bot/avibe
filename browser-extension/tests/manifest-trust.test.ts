import { describe, expect, it } from 'vitest';
import { base64url, utf8 } from '../lib/encoding';
import { matchesPin, updateKnownPin, verifyManifest } from '../lib/manifest-trust';

const keys = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
const standby = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
const raw = async (key: CryptoKey) => base64url(new Uint8Array(await crypto.subtle.exportKey('raw', key)));
const authority = {
  issuer: 'https://account.example', clientId: 'browser', accountId: 'account',
  roots: { active: await raw(keys.publicKey), standby: await raw(standby.publicKey) },
};
const entry = {
  instance_id: 'instance', binding_id: 'binding', key_version: 1, origin: 'https://instance.example',
  public_key: base64url(new Uint8Array(32).fill(1)),
};

async function signedEntry(candidate?: unknown, time = 110, kid = 'active', signer = keys.privateKey, issued = 100) {
  const header = { typ: 'avibe-browser-manifest+jwt', alg: 'EdDSA', kid };
  const manifest = {
    v: 1, iss: authority.issuer, aud: authority.clientId, sub: authority.accountId, iat: issued, exp: 200,
    instances: [{ ...entry, ...(candidate === undefined ? {} : { local_candidate: candidate }) }],
  };
  const data = [header, manifest].map((part) => base64url(utf8.encode(JSON.stringify(part)))).join('.');
  const signature = await crypto.subtle.sign('Ed25519', signer, utf8.encode(data));
  return verifyManifest(`${data}.${base64url(new Uint8Array(signature))}`, authority, time);
}

describe('manifest signing root rotation', () => {
  it.each(['unknown', 'constructor', '__proto__'])('rejects the unconfigured kid %s even with a trusted signature', async (kid) => {
    await expect(signedEntry(undefined, 110, kid)).rejects.toThrow('Untrusted manifest signer');
  });

  it('verifies with the selected root only and preserves an existing instance pin after rotation', async () => {
    await expect(signedEntry(undefined, 110, 'standby', keys.privateKey)).rejects.toThrow('Invalid manifest signature');
    const initial = await signedEntry();
    const previous = updateKnownPin(undefined, initial.instances.get(entry.instance_id)!, initial.issued);
    const rotated = await signedEntry(undefined, 120, 'standby', standby.privateKey, 111);
    const current = updateKnownPin(previous, rotated.instances.get(entry.instance_id)!, rotated.issued);
    expect(current).toEqual({ ...previous, issued: 111 });
  });
});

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
