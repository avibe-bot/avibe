import { describe, expect, it } from 'vitest';
import { base64url, utf8 } from '../lib/encoding';
import { matchesPin, updateKnownPin, verifyManifest, withoutLanCandidates } from '../lib/manifest-trust';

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

async function signedEntry(candidate?: unknown, time = 110, kid = 'active', signer = keys.privateKey, issued = 100, lan?: unknown) {
  const header = { typ: 'avibe-browser-manifest+jwt', alg: 'EdDSA', kid };
  const manifest = {
    v: 1, iss: authority.issuer, aud: authority.clientId, sub: authority.accountId, iat: issued, exp: 200,
    instances: [{ ...entry, ...(candidate === undefined ? {} : { local_candidate: candidate }),
      ...(lan === undefined ? {} : { lan_candidates: lan }) }],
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

describe('signed LAN candidates', () => {
  const one = { host: '192.168.70.20', port: 49153, exp: 150 };
  const two = { host: '10.20.30.40', port: 49154, exp: 180 };
  const signedLan = (lan: unknown, time = 110) =>
    signedEntry({ port: 49152, exp: 180 }, time, 'active', keys.privateKey, 100, lan);

  it('keeps the loopback hint and drops expired LAN addresses without changing the pin', async () => {
    const first = (await signedLan([one, two])).instances.get(entry.instance_id)!;
    const later = (await signedLan([one, two], 151)).instances.get(entry.instance_id)!;
    expect(first.lanCandidates).toEqual([
      { host: one.host, port: one.port, expires: one.exp },
      { host: two.host, port: two.port, expires: two.exp },
    ]);
    expect(later.lanCandidates).toEqual(first.lanCandidates!.slice(1));
    expect(matchesPin(later, first)).toBe(true);
    expect(withoutLanCandidates(later)).toMatchObject({ localCandidate: { port: 49152, expires: 180 } });
    expect(withoutLanCandidates(later)).not.toHaveProperty('lanCandidates');
  });

  it.each([
    [], [one, { ...one, port: 50000 }], [one, two, { ...two, host: '172.16.1.2' }],
    ...['127.0.0.1', '100.64.0.1', '169.254.1.2', '172.32.1.2', '8.8.8.8', '::1',
      '192.168.1.01', '192.168.1.1\n', '192.168.1.256', '192.168.1.1.example'].map((host) => [{ ...one, host }]),
    [{ ...one, port: 443 }], [{ ...one, exp: 201 }], [{ ...one, url: 'http://192.168.1.1/' }],
  ].map((candidates) => [candidates]))('rejects malformed LAN input %j', async (candidates) => {
    await expect(signedLan(candidates)).rejects.toThrow();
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
