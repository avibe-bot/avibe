import { describe, expect, it, vi } from 'vitest';
import { Aes256Gcm, CipherSuite, HkdfSha256 } from '@hpke/core';
import { DhkemX25519HkdfSha256 } from '@hpke/dhkem-x25519';

import vectors from './__fixtures__/p2_core_crypto.json';
import reboxVector from './__fixtures__/rebox_standard_reveal.json';
import externalSourceVector from './__fixtures__/external_source.json';
import {
  BLIND_BOX_AAD_DOMAIN,
  BLIND_BOX_SCHEME,
  avaultPublicKeyFingerprint,
  base64ToBytes,
  blindBoxAad,
  blindBoxAadHex,
  blindBoxAgentDeliverOperationHash,
  blindBoxAgentSignOperationHash,
  blindBoxOperationHash,
  blindBoxStandardRevealOperationHash,
  buildWrapMeta,
  bytesToBase64,
  bytesFromHex,
  bytesToHexString,
  derivePasskeyKek,
  externalSourceConnectBlindBoxContext,
  generateSigningKey,
  generateStandardRevealKeypair,
  importSigningKey,
  keypairImportBlindBoxContext,
  newExternalSourceId,
  newVmk,
  passkeyPrfSaltEntries,
  passkeyPrfSalts,
  protectedDekReleaseBlindBoxContext,
  protectedRecordAadHex,
  releaseProtectedDek,
  sealBlindBox,
  sealExternalSourceConnectBlindBox,
  sealProtected,
  openProtected,
  packProtectedRecord,
  unpackProtectedRecord,
  signDigest,
  signProtectedDigest,
  SIGN_SCHEME_ECDSA_SECP256K1_DER,
  SIGN_SCHEME_ECDSA_SECP256K1_RECOVERABLE,
  SIGN_SCHEME_SCHNORR_SECP256K1_BIP340,
  standardCreateBlindBoxContext,
  standardRevealBlindBoxContext,
  unwrapProtectedDek,
  unwrapVmk,
  WRAP_META_VERSION,
  WRAP_SCHEME,
  webAuthnPrfExtensionInput,
  type SignatureScheme,
  type BlindBoxContext,
  type SolanaKeyImportFormat,
} from './vaultCrypto';

type P2Vectors = typeof vectors;

const p2 = vectors as P2Vectors;
const encoder = new TextEncoder();
const vectorBlindBoxName = p2.blind_box.context.name;

function arrayBuffer(bytes: Uint8Array): ArrayBuffer {
  const out = new ArrayBuffer(bytes.byteLength);
  new Uint8Array(out).set(bytes);
  return out;
}

async function hkdfSha256(ikm: Uint8Array, salt: string, info: string, length: number): Promise<Uint8Array> {
  const key = await crypto.subtle.importKey('raw', arrayBuffer(ikm), 'HKDF', false, ['deriveBits']);
  return new Uint8Array(
    await crypto.subtle.deriveBits(
      {
        name: 'HKDF',
        hash: 'SHA-256',
        salt: encoder.encode(salt),
        info: encoder.encode(info),
      },
      key,
      length * 8,
    ),
  );
}

async function aesgcmEncryptForTest(key: Uint8Array, nonce: Uint8Array, plaintext: Uint8Array): Promise<Uint8Array> {
  const cryptoKey = await crypto.subtle.importKey('raw', arrayBuffer(key), 'AES-GCM', false, ['encrypt']);
  return new Uint8Array(
    await crypto.subtle.encrypt(
      {
        name: 'AES-GCM',
        iv: arrayBuffer(nonce),
      },
      cryptoKey,
      arrayBuffer(plaintext),
    ),
  );
}

async function malformedPasskeyVmkCopy(prfOutput: Uint8Array, prfSalt: Uint8Array, plaintext: Uint8Array) {
  const nonce = new Uint8Array(12).fill(0x5a);
  const kek = await derivePasskeyKek(prfOutput, prfSalt);
  try {
    const wrapped = await aesgcmEncryptForTest(kek, nonce, plaintext);
    return {
      kind: 'passkey',
      kdf: 'webauthn-prf-hkdf-sha256',
      prf_salt: bytesToBase64(prfSalt),
      nonce: bytesToBase64(nonce),
      wrapped: bytesToBase64(wrapped),
    };
  } finally {
    kek.fill(0);
  }
}

async function avaultVectorReceiverKey(): Promise<CryptoKeyPair> {
  const suite = new CipherSuite({
    kem: new DhkemX25519HkdfSha256(),
    kdf: new HkdfSha256(),
    aead: new Aes256Gcm(),
  });
  const ikm = await hkdfSha256(
    bytesFromHex(p2.blind_box.master_key_hex),
    'avault:blind-box:receiver-salt:v1',
    'avault:blind-box:receiver-x25519:v1',
    32,
  );
  return suite.kem.deriveKeyPair(ikm);
}

async function openBlindBox(box: { enc: string; ct: string }, aad: Uint8Array): Promise<Uint8Array> {
  const suite = new CipherSuite({
    kem: new DhkemX25519HkdfSha256(),
    kdf: new HkdfSha256(),
    aead: new Aes256Gcm(),
  });
  return new Uint8Array(
    await suite.open(
      {
        recipientKey: (await avaultVectorReceiverKey()).privateKey,
        enc: base64ToBytes(box.enc),
        info: encoder.encode(p2.blind_box.hpke_info_utf8),
      },
      base64ToBytes(box.ct),
      aad,
    ),
  );
}

function approvalFromVector(vector: (typeof p2.blind_box_aad_examples.cases)[number]) {
  return {
    nonce: bytesFromHex(vector.approval_nonce_hex),
    expiresAtUnix: vector.approval_expires_at_unix ?? 0,
  };
}

async function blindBoxContextFromVector(vector: (typeof p2.blind_box_aad_examples.cases)[number]): Promise<BlindBoxContext> {
  switch (vector.purpose) {
    case 'seal':
      return standardCreateBlindBoxContext(vector.name);
    case 'keypair-import': {
      const [curve, format] = vector.sign_scheme.split(':');
      return keypairImportBlindBoxContext(vector.name, format as SolanaKeyImportFormat, curve as 'ed25519');
    }
    case 'agent-deliver':
      return await protectedDekReleaseBlindBoxContext(vector.name, {
        kind: 'agent-deliver',
        grantId: vector.grant_id,
        ttlSecs: vector.ttl_secs,
        approval: approvalFromVector(vector),
        operationHash: vector.operation_hash_hex,
      });
    case 'agent-sign':
      return await protectedDekReleaseBlindBoxContext(vector.name, {
        kind: 'agent-sign',
        grantId: vector.grant_id,
        signatureScheme: vector.sign_scheme as SignatureScheme,
        digest: vector.digest_hex,
        ttlSecs: vector.ttl_secs,
        approval: approvalFromVector(vector),
        operationHash: vector.operation_hash_hex,
      });
    default:
      throw new Error(`unexpected blind-box AAD vector purpose: ${vector.purpose}`);
  }
}

describe('vaultCrypto signing vectors', () => {
  it('matches avault secp256k1 signatures byte-for-byte', () => {
    for (const vector of p2.signing.schemes) {
      const scheme = vector.scheme as SignatureScheme;
      const result = signDigest(p2.signing.private_key_hex, p2.signing.digest_hex, scheme, {
        schnorrAuxRand:
          scheme === SIGN_SCHEME_SCHNORR_SECP256K1_BIP340 ? p2.signing.schnorr_aux_rand_hex : undefined,
      });

      expect(result.signature).toBe(vector.signature_hex);
      expect(result.recovery_id).toBe(vector.recovery_id);
    }
  });

  it('keeps the ECDSA recoverable signature as r||s plus recovery id', () => {
    const result = signDigest(
      p2.signing.private_key_hex,
      p2.signing.digest_hex,
      SIGN_SCHEME_ECDSA_SECP256K1_RECOVERABLE,
    );

    expect(result.signature).toHaveLength(128);
    expect(result.recovery_id).toBe(0);
  });

  it('returns DER and BIP340 encodings for their wire schemes', () => {
    const der = signDigest(p2.signing.private_key_hex, p2.signing.digest_hex, SIGN_SCHEME_ECDSA_SECP256K1_DER);
    const schnorr = signDigest(
      p2.signing.private_key_hex,
      p2.signing.digest_hex,
      SIGN_SCHEME_SCHNORR_SECP256K1_BIP340,
      { schnorrAuxRand: p2.signing.schnorr_aux_rand_hex },
    );

    expect(der.signature.startsWith('30')).toBe(true);
    expect(schnorr.signature).toHaveLength(128);
    expect(der.recovery_id).toBeNull();
    expect(schnorr.recovery_id).toBeNull();
  });
});

describe('vaultCrypto blind boxes', () => {
  // Shared positive vectors permit field names for seal/deliver; pin the boundary so widening
  // that grammar cannot silently allow fields on signing keys or nested/invalid field names.
  it.each(['LOGIN.Password', 'LOGIN.1password', 'LOGIN.user.name', `LOGIN.${'x'.repeat(65)}`, '.password'])(
    'rejects malformed field record %s', (name) => {
      expect(() => standardCreateBlindBoxContext(name)).toThrow('record name');
    },
  );

  it('rejects field records for signing even though they are valid seal records', async () => {
    const vector = p2.blind_box_aad_examples.cases.find((example) => example.purpose === 'agent-sign')!;
    await expect(protectedDekReleaseBlindBoxContext('KEY.password', {
      kind: 'agent-sign', grantId: vector.grant_id, signatureScheme: vector.sign_scheme as SignatureScheme,
      digest: vector.digest_hex, ttlSecs: vector.ttl_secs!, approval: approvalFromVector(vector),
      operationHash: vector.operation_hash_hex,
    })).rejects.toThrow('secret name');
    expect(() => blindBoxAad({
      purpose: 'agent-sign', name: 'KEY.password', grantId: vector.grant_id,
      signScheme: vector.sign_scheme as SignatureScheme, digest: bytesFromHex(vector.digest_hex),
      ttlSecs: vector.ttl_secs!, approvalNonce: bytesFromHex(vector.approval_nonce_hex),
      approvalExpiresAtUnix: vector.approval_expires_at_unix!, operationHash: bytesFromHex(vector.operation_hash_hex),
    })).toThrow('secret name');
    const vmk = newVmk();
    const key = importSigningKey('01'.padStart(64, '0'));
    const sealed = await sealProtected(key.privateKey, vmk, { name: 'KEY.password' });
    await expect(signProtectedDigest(
      sealed, vmk, { name: 'KEY.password' }, vector.digest_hex, vector.sign_scheme as SignatureScheme,
    )).rejects.toThrow('secret name');
  });

  it('matches all shared avault blind-box AAD examples byte-for-byte', async () => {
    expect(p2.blind_box.aad_domain_utf8).toBe(BLIND_BOX_AAD_DOMAIN);
    expect(p2.blind_box_aad_examples.wrap_scheme).toBe(WRAP_SCHEME);
    expect(p2.blind_box_aad_examples.version).toBe(WRAP_META_VERSION);
    for (const vector of p2.blind_box_aad_examples.cases) {
      expect(blindBoxAadHex(await blindBoxContextFromVector(vector))).toBe(vector.aad_hex);
    }
  });

  it('derives shared operation hash examples from length-prefixed fields', async () => {
    const agentDeliver = p2.blind_box_aad_examples.cases.find((vector) => vector.purpose === 'agent-deliver');
    const agentSign = p2.blind_box_aad_examples.cases.find((vector) => vector.purpose === 'agent-sign');
    if (!agentDeliver || !agentSign) {
      throw new Error('missing shared operation-hash examples');
    }

    for (const vector of p2.blind_box_aad_examples.cases) {
      if (!vector.operation_hash_hex || !vector.operation_hash_fields_hex) {
        continue;
      }
      await expect(
        blindBoxOperationHash(vector.operation_hash_fields_hex.map(bytesFromHex)).then(bytesToHexString),
      ).resolves.toBe(vector.operation_hash_hex);
    }
    await expect(
      blindBoxAgentDeliverOperationHash(agentDeliver.name, agentDeliver.ttl_secs).then(bytesToHexString),
    ).resolves.toBe(agentDeliver.operation_hash_hex);
    await expect(
      blindBoxAgentSignOperationHash(
        agentSign.sign_scheme as SignatureScheme,
        agentSign.digest_hex,
        agentSign.ttl_secs,
      ).then(bytesToHexString),
    ).resolves.toBe(agentSign.operation_hash_hex);
  });

  // avault opens a pasted Solana secret key only under the name, curve and format it was sealed
  // for. The shared vector is a box avault itself sealed: opening it proves the two sides build
  // the same AAD, which a wrong layout here would break for every import.
  it('opens the shared avault keypair-import box and binds a new one to its name and format', async () => {
    const vector = p2.keypair_import_blind_box;
    const context = keypairImportBlindBoxContext(vector.context.name, vector.context.format as SolanaKeyImportFormat);
    expect(blindBoxAadHex(context)).toBe(vector.aad_hex);
    await expect(openBlindBox(vector.box, blindBoxAad(context))).resolves.toEqual(bytesFromHex(vector.plaintext_hex));

    const secret = encoder.encode('not a real key');
    const box = await sealBlindBox(new Uint8Array(secret), { public_key: vector.public_key, fingerprint: vector.fingerprint }, context);
    await expect(openBlindBox(box, blindBoxAad(context))).resolves.toEqual(secret);
    for (const other of [
      keypairImportBlindBoxContext(vector.context.name, 'solana-cli-json'),
      keypairImportBlindBoxContext('OTHER_KEY', 'base58-secret'),
      standardCreateBlindBoxContext(vector.context.name),
    ]) {
      await expect(openBlindBox(box, blindBoxAad(other))).rejects.toThrow();
    }
    expect(() => keypairImportBlindBoxContext('KEY.field', 'base58-secret')).toThrow('secret name');
    expect(() => keypairImportBlindBoxContext('KEY', 'mnemonic' as SolanaKeyImportFormat)).toThrow('import format');
  });

  it('opens the shared avault blind-box vector with the recorded operation-context AAD', async () => {
    const context = standardCreateBlindBoxContext(p2.blind_box.context.name);
    expect(blindBoxAadHex(context)).toBe(p2.blind_box.aad_hex);
    await expect(openBlindBox(p2.blind_box.box, blindBoxAad(context))).resolves.toEqual(
      bytesFromHex(p2.blind_box.plaintext_hex),
    );
  });

  it('seals to the avault public key with the operation-context AAD', async () => {
    const plaintext = encoder.encode('blind secret');
    const context = standardCreateBlindBoxContext(vectorBlindBoxName);
    const box = await sealBlindBox(base64ToBytes(bytesToBase64(plaintext)), {
      public_key: p2.blind_box.public_key,
      fingerprint: p2.blind_box.fingerprint,
    }, context);

    expect(box.scheme).toBe(BLIND_BOX_SCHEME);
    expect(base64ToBytes(box.enc)).toHaveLength(32);
    expect(base64ToBytes(box.ct).length).toBeGreaterThan(16);
    expect(Object.keys(box).sort()).toEqual(['ct', 'enc', 'scheme']);
    await expect(openBlindBox(box, blindBoxAad(context))).resolves.toEqual(plaintext);
    await expect(openBlindBox(box, blindBoxAad(standardCreateBlindBoxContext('OTHER_SECRET')))).rejects.toThrow();
  });

  // The HPKE dependency supplies X25519: a valid-length but low-order recipient
  // must fail in encapsulation, not produce a box with a predictable shared secret.
  // AAD/fingerprint negatives above do not exercise this primitive boundary.
  it.each([0, 1])('rejects low-order X25519 recipient u=%i before producing a blind box', async (u) => {
    const publicKey = new Uint8Array(32);
    publicKey[0] = u;
    await expect(
      sealBlindBox('synthetic secret', bytesToBase64(publicKey), standardCreateBlindBoxContext('TEST_SECRET')),
    ).rejects.toThrow('invalid private or public key received');
  });

  it('rejects a substituted avault public key when a fingerprint is pinned', async () => {
    await expect(
      sealBlindBox('x', {
        public_key: p2.blind_box.public_key,
        fingerprint: '00'.repeat(32),
      }, standardCreateBlindBoxContext(vectorBlindBoxName)),
    ).rejects.toThrow(/fingerprint/);
  });

  it('enforces the daemon vault secret-name syntax before producing AAD', async () => {
    expect(() => standardCreateBlindBoxContext('OPENAI_API_KEY')).not.toThrow();
    expect(() => standardCreateBlindBoxContext('openAi_key')).not.toThrow();
    expect(() => standardCreateBlindBoxContext(' OPENAI_API_KEY ')).toThrow(/secret name/);
    expect(() => standardCreateBlindBoxContext('1OPENAI_KEY')).toThrow(/secret name/);
    await expect(
      protectedDekReleaseBlindBoxContext('1OPENAI_KEY', {
        kind: 'agent-deliver',
        grantId: 'gr_123',
        ttlSecs: 60,
        approval: { nonce: new Uint8Array(16).fill(1), expiresAtUnix: 1 },
        operationHash: '00'.repeat(32),
      }),
    ).rejects.toThrow(/secret name/);
  });
});

describe('vaultCrypto protected hierarchy', () => {
  it('wraps and unwraps the VMK with a passkey PRF copy only', async () => {
    const vmk = newVmk();
    const prfSalt = new Uint8Array(32).fill(0x11);
    const prfOutput = new Uint8Array(32).fill(0x22);
    const wrapMeta = await buildWrapMeta(vmk, [{ kind: 'passkey', prfOutput, prfSalt, credentialId: 'cred-1' }]);

    await expect(unwrapVmk(wrapMeta, { kind: 'passkey', prfOutput })).resolves.toEqual(vmk);
    await expect(
      unwrapVmk(wrapMeta, { kind: 'passkey', prfOutput, prfSalt: new Uint8Array(32).fill(0x99) }),
    ).rejects.toThrow(/unwrapped/);
    const copies = JSON.parse(wrapMeta).copies as Array<{ kind: string; kdf?: string }>;
    expect(copies).toHaveLength(1);
    expect(copies[0]).toEqual(expect.objectContaining({ kind: 'passkey', kdf: 'webauthn-prf-hkdf-sha256' }));
    expect(passkeyPrfSalts(wrapMeta)).toEqual([prfSalt]);
    expect(passkeyPrfSaltEntries(wrapMeta)).toEqual([{ prfSalt, credentialId: 'cred-1' }]);
    expect(webAuthnPrfExtensionInput(prfSalt).prf.eval.first.byteLength).toBe(32);
  });

  it('keeps setup passkey PRF bytes and credential id intact through wrap_meta', async () => {
    const vmk = newVmk();
    const prfSalt = new Uint8Array(32).fill(0x11);
    const prfOutput = new Uint8Array(32).fill(0x22);
    const credentialId = '/Wz4YbtaoR9NBzQH1amGZagS0BmEdIh2dS8OIbpdN2WftQMJlny4PP4I';

    const wrapMeta = await buildWrapMeta(vmk, [{ kind: 'passkey', prfOutput, prfSalt, credentialId }]);

    await expect(unwrapVmk(wrapMeta, { kind: 'passkey', prfOutput })).resolves.toEqual(vmk);
    expect(passkeyPrfSaltEntries(wrapMeta)).toEqual([{ prfSalt, credentialId }]);
    expect(prfOutput).toEqual(new Uint8Array(32).fill(0x22));
  });

  it('skips malformed authenticated VMK copies and tries the next valid copy', async () => {
    const vmk = newVmk();
    const prfSalt = new Uint8Array(32).fill(0x11);
    const prfOutput = new Uint8Array(32).fill(0x22);
    const malformed = await malformedPasskeyVmkCopy(prfOutput, prfSalt, new Uint8Array(31).fill(0x44));
    const valid = await buildWrapMeta(vmk, [{ kind: 'passkey', prfOutput, prfSalt }]);
    const combined = JSON.stringify({
      v: 1,
      copies: [malformed, ...JSON.parse(valid).copies],
    });

    await expect(unwrapVmk(combined, { kind: 'passkey', prfOutput, prfSalt })).resolves.toEqual(vmk);
  });

  it('rejects missing or malformed passkey wrap factors before deriving VMK copies', async () => {
    const vmk = newVmk();

    await expect(buildWrapMeta(vmk, [])).rejects.toThrow(/factor/);
    await expect(
      buildWrapMeta(vmk, [{ kind: 'passkey', prfOutput: new Uint8Array(), prfSalt: new Uint8Array(32).fill(0x11) }]),
    ).rejects.toThrow(/empty/);
    await expect(
      buildWrapMeta(vmk, [
        { kind: 'passkey', prfOutput: new Uint8Array(32).fill(0x22), prfSalt: new Uint8Array(31).fill(0x11) },
      ]),
    ).rejects.toThrow(/PRF salt/);
  });

  it('wraps a protected value with a per-record DEK and releases only that DEK', async () => {
    const vmk = newVmk();
    const recordContext = { name: 'OPENAI_API_KEY' };
    const sealed = await sealProtected(new TextEncoder().encode('protected value'), vmk, recordContext);
    const dek = await unwrapProtectedDek(sealed, vmk, recordContext);
    const agentDeliver = p2.blind_box_aad_examples.cases.find((vector) => vector.purpose === 'agent-deliver');
    const agentSign = p2.blind_box_aad_examples.cases.find((vector) => vector.purpose === 'agent-sign');
    if (!agentDeliver || !agentSign) {
      throw new Error('missing shared agent AAD examples');
    }
    const context = await protectedDekReleaseBlindBoxContext('OPENAI_API_KEY', {
      kind: 'agent-deliver',
      grantId: agentDeliver.grant_id,
      ttlSecs: agentDeliver.ttl_secs,
      approval: approvalFromVector(agentDeliver),
      operationHash: agentDeliver.operation_hash_hex,
    });
    const avaultPublicKey = {
      public_key: p2.blind_box.public_key,
      fingerprint: p2.blind_box.fingerprint,
    };
    const released = await releaseProtectedDek(sealed, vmk, avaultPublicKey, recordContext, context);

    expect(dek).toHaveLength(32);
    expect(protectedRecordAadHex(recordContext)).toBe('4f50454e41495f4150495f4b45596d616368696e652d61657367636d2d763101');
    expect(protectedRecordAadHex(recordContext)).not.toBe(protectedRecordAadHex({ name: 'OTHER_SIGNING_KEY' }));
    expect(released.scheme).toBe(BLIND_BOX_SCHEME);
    expect(base64ToBytes(released.enc)).toHaveLength(32);
    expect(base64ToBytes(released.ct).length).toBe(32 + 16);
    await expect(unwrapProtectedDek(sealed, vmk, { name: 'OTHER_SIGNING_KEY' })).rejects.toThrow();
    await expect(releaseProtectedDek(sealed, vmk, { public_key: p2.blind_box.public_key }, recordContext, context)).rejects.toThrow(
      /fingerprint/,
    );
    await expect(
      releaseProtectedDek(
        { ...sealed, wrapped_dek: bytesToBase64(new Uint8Array(48).fill(0x7f)) },
        vmk,
        { public_key: p2.blind_box.public_key, fingerprint: '00'.repeat(32) },
        recordContext,
        context,
      ),
    ).rejects.toThrow(/fingerprint/);
    const badPublicKey = {
      public_key: bytesToBase64(new Uint8Array(31).fill(0x5a)),
    };
    await expect(
      releaseProtectedDek(
        { ...sealed, wrapped_dek: bytesToBase64(new Uint8Array(48).fill(0x7f)) },
        vmk,
        { ...badPublicKey, fingerprint: await avaultPublicKeyFingerprint(badPublicKey) },
        recordContext,
        context,
      ),
    ).rejects.toThrow(/public key/);
    await expect(releaseProtectedDek(sealed, vmk, avaultPublicKey, { name: 'OTHER_SIGNING_KEY' }, context)).rejects.toThrow(
      /record name/,
    );
    await expect(openBlindBox(released, blindBoxAad(context))).resolves.toEqual(dek);
    await expect(
      protectedDekReleaseBlindBoxContext('OPENAI_API_KEY', {
        kind: 'agent-deliver',
        grantId: agentDeliver.grant_id,
        ttlSecs: 999,
        approval: approvalFromVector(agentDeliver),
        operationHash: agentDeliver.operation_hash_hex,
      }),
    ).rejects.toThrow(/operation hash/);
    await expect(
      releaseProtectedDek(
        { ...sealed, wrapped_dek: bytesToBase64(new Uint8Array(48).fill(0x7f)) },
        vmk,
        avaultPublicKey,
        recordContext,
        { ...context, operationHash: new Uint8Array(32).fill(0x42) },
      ),
    ).rejects.toThrow(/operation hash/);
    const signContext = await protectedDekReleaseBlindBoxContext('OPENAI_API_KEY', {
      kind: 'agent-sign',
      grantId: agentSign.grant_id,
      digest: agentSign.digest_hex,
      ttlSecs: agentSign.ttl_secs,
      signatureScheme: agentSign.sign_scheme as SignatureScheme,
      approval: approvalFromVector(agentSign),
      operationHash: agentSign.operation_hash_hex,
    });
    await expect(releaseProtectedDek(sealed, vmk, avaultPublicKey, recordContext, signContext)).rejects.toThrow(
      /signed locally/,
    );
    await expect(
      openBlindBox(
        released,
        blindBoxAad(
          await protectedDekReleaseBlindBoxContext('OPENAI_API_KEY', {
            kind: 'agent-deliver',
            grantId: 'other-grant',
            ttlSecs: agentDeliver.ttl_secs,
            approval: approvalFromVector(agentDeliver),
            operationHash: agentDeliver.operation_hash_hex,
          }),
        ),
      ),
    ).rejects.toThrow();
  });

  it('copies ArrayBuffer inputs before zeroizing local buffers', () => {
    const key = bytesFromHex(p2.signing.private_key_hex);
    const keyBuffer = key.buffer.slice(key.byteOffset, key.byteOffset + key.byteLength);
    signDigest(keyBuffer, p2.signing.digest_hex, SIGN_SCHEME_ECDSA_SECP256K1_RECOVERABLE);
    expect(bytesToHexString(new Uint8Array(keyBuffer))).toBe(p2.signing.private_key_hex);
  });

  it('does not wipe caller-owned VMK ArrayBuffers when unwrapping protected DEKs', async () => {
    const vmk = newVmk();
    const vmkBuffer = vmk.buffer.slice(vmk.byteOffset, vmk.byteOffset + vmk.byteLength);
    const sealed = await sealProtected(new TextEncoder().encode('protected value'), vmkBuffer, { name: 'OPENAI_API_KEY' });
    await expect(unwrapProtectedDek(sealed, vmkBuffer, { name: 'OPENAI_API_KEY' })).resolves.toHaveLength(32);
    expect(bytesToHexString(new Uint8Array(vmkBuffer))).toBe(bytesToHexString(vmk));
  });

  it('does not wipe caller-owned protected plaintext ArrayBuffers after sealing', async () => {
    const vmk = newVmk();
    const plaintext = new TextEncoder().encode('protected value');
    const plaintextBuffer = plaintext.buffer.slice(plaintext.byteOffset, plaintext.byteOffset + plaintext.byteLength);
    await sealProtected(plaintextBuffer, vmk, { name: 'OPENAI_API_KEY' });

    expect(new TextDecoder().decode(plaintextBuffer)).toBe('protected value');
  });

  it('derives a stable passkey KEK from WebAuthn PRF output and salt', async () => {
    const prfOutput = new Uint8Array(32).fill(7);
    const prfSalt = new Uint8Array(32).fill(9);

    expect(bytesToHexString(await derivePasskeyKek(prfOutput, prfSalt))).toBe(
      bytesToHexString(await derivePasskeyKek(prfOutput, prfSalt)),
    );
  });
});

describe('protected record storage composition', () => {
  it('packs a sealed record and unpacks it for a clean open round-trip', async () => {
    const vmk = newVmk();
    const prfSalt = new Uint8Array(32).fill(0x11);
    const prfOutput = new Uint8Array(32).fill(0x22);
    const wrapMeta = await buildWrapMeta(vmk, [{ kind: 'passkey', prfOutput, prfSalt }]);
    const context = { name: 'OPENAI_API_KEY' };
    const sealed = await sealProtected(new TextEncoder().encode('sk-secret-value'), vmk, context);

    const envelope = packProtectedRecord(sealed, wrapMeta);
    expect(JSON.parse(envelope.wrap_meta).scheme).toBe(WRAP_SCHEME);
    const restored = unpackProtectedRecord(envelope);
    const vmkAgain = await unwrapVmk(restored.vmkWrapMeta, { kind: 'passkey', prfOutput, prfSalt });
    const opened = await openProtected(restored.sealed, vmkAgain, context);

    expect(new TextDecoder().decode(opened)).toBe('sk-secret-value');
  });

  it('refuses to fold a DEK into a wrap_meta that already carries one', async () => {
    const vmk = newVmk();
    const wrapMeta = await buildWrapMeta(vmk, [
      { kind: 'passkey', prfOutput: new Uint8Array(32).fill(0x22), prfSalt: new Uint8Array(32).fill(0x11) },
    ]);
    const sealed = await sealProtected(new TextEncoder().encode('v'), vmk, { name: 'NAME' });
    const once = packProtectedRecord(sealed, wrapMeta);
    expect(() => packProtectedRecord(sealed, once.wrap_meta)).toThrow();
  });
});

describe('vaultCrypto signing key generation', () => {
  it('generates a valid, chain-agnostic secp256k1 signing key', () => {
    const key = generateSigningKey();
    expect(key.privateKey).toBeInstanceOf(Uint8Array);
    expect(key.privateKey.length).toBe(32);
    // Compressed secp256k1 public key: 33 bytes (66 hex), 0x02/0x03 prefix.
    expect(key.publicKey).toMatch(/^0[23][0-9a-f]{64}$/);
    // The key works with the supported signing schemes (signDigest copies its
    // input, so the private key stays usable afterwards).
    expect(() =>
      signDigest(key.privateKey, p2.signing.digest_hex, SIGN_SCHEME_ECDSA_SECP256K1_RECOVERABLE),
    ).not.toThrow();
    expect(key.privateKey.some((b) => b !== 0)).toBe(true);
  });

  it('derives the same public key on import as on generation', () => {
    const key = generateSigningKey();
    expect(importSigningKey(key.privateKey).publicKey).toBe(key.publicKey);
  });

  it('imports a known private key deterministically (hex)', () => {
    const a = importSigningKey(p2.signing.private_key_hex);
    const b = importSigningKey(p2.signing.private_key_hex);
    expect(a.publicKey).toBe(b.publicKey);
    expect(a.publicKey).toMatch(/^0[23][0-9a-f]{64}$/);
  });

  it('rejects an invalid private key', () => {
    expect(() => importSigningKey('00'.repeat(32))).toThrow(); // zero scalar
    expect(() => importSigningKey('zz')).toThrow(); // not hex / wrong length
  });
});

describe('vaultCrypto Standard-tier reveal re-boxing', () => {
  it('matches the cross-language avault rebox known-answer vector through the production viewer', async () => {
    const recipientPub = base64ToBytes(reboxVector.recipient_public_key);
    const opHash = await blindBoxStandardRevealOperationHash(
      reboxVector.context.request_id,
      reboxVector.context.name,
      recipientPub,
    );
    expect(bytesToHexString(opHash)).toBe(reboxVector.operation_hash_hex);

    const ctx = await standardRevealBlindBoxContext(
      reboxVector.context.request_id,
      reboxVector.context.name,
      recipientPub,
    );
    expect(blindBoxAadHex(ctx)).toBe(reboxVector.aad_hex);

    const kem = new DhkemX25519HkdfSha256();
    const skBytes = bytesFromHex(reboxVector.recipient_private_key_hex);
    const privateKey = await kem.deserializePrivateKey(
      skBytes.buffer.slice(skBytes.byteOffset, skBytes.byteOffset + skBytes.byteLength) as ArrayBuffer,
    );
    const publicKey = await kem.deserializePublicKey(
      recipientPub.buffer.slice(recipientPub.byteOffset, recipientPub.byteOffset + recipientPub.byteLength) as ArrayBuffer,
    );
    const spy = vi.spyOn(DhkemX25519HkdfSha256.prototype, 'generateKeyPair').mockResolvedValueOnce({
      privateKey,
      publicKey,
    });
    const viewer = await generateStandardRevealKeypair();
    spy.mockRestore();

    try {
      expect(viewer.publicKeyB64).toBe(reboxVector.recipient_public_key);
      const expectedSha = bytesToHexString(
        new Uint8Array(
          await globalThis.crypto.subtle.digest(
            'SHA-256',
            recipientPub.buffer.slice(recipientPub.byteOffset, recipientPub.byteOffset + recipientPub.byteLength) as ArrayBuffer,
          ),
        ),
      );
      expect(viewer.publicKeySha256).toBe(expectedSha);

      const expectedPlaintext = new TextDecoder().decode(bytesFromHex(reboxVector.plaintext_hex));
      const box = reboxVector.box as { scheme: typeof BLIND_BOX_SCHEME; enc: string; ct: string };
      await expect(
        viewer.open(box, reboxVector.context.request_id, reboxVector.context.name),
      ).resolves.toBe(expectedPlaintext);

      await expect(
        viewer.open(box, 'wrong-request-id', reboxVector.context.name),
      ).rejects.toThrow();
    } finally {
      viewer.destroy();
    }
    const rawPrivate = (privateKey as unknown as { key?: Uint8Array }).key;
    if (rawPrivate instanceof Uint8Array) {
      expect(rawPrivate.every((b) => b === 0)).toBe(true);
    }
  });

  it('preserves a leading U+FEFF character and wipes key material on destroy', async () => {
    const viewer = await generateStandardRevealKeypair();
    const requestId = 'stdrev_ephemeral_test';
    const name = 'PHONE_PROXY_PASSWORD';
    const recipientPub = base64ToBytes(viewer.publicKeyB64);
    expect(recipientPub).toHaveLength(32);

    const bomSecret = '\ufeffdemo-bom-pass';
    const ctx = await standardRevealBlindBoxContext(requestId, name, recipientPub);
    const box = await sealBlindBox(bomSecret, viewer.publicKeyB64, ctx);
    const decoded = await viewer.open(box, requestId, name);
    expect(decoded).toBe(bomSecret);
    expect(decoded.length).toBe(bomSecret.length);

    viewer.destroy();
    await expect(viewer.open(box, requestId, name)).rejects.toThrow('destroyed');
  });
});

describe('vaultCrypto external-source-connect blind box', () => {
  it('reproduces the shared avault external_source.json blind_box vector byte for byte', async () => {
    const v = externalSourceVector.blind_box;
    const context = externalSourceConnectBlindBoxContext(
      v.context.name,
      {
        nonce: base64ToBytes(v.context.approval.nonce),
        expiresAtUnix: v.context.approval.expires_at_unix,
      },
      'onepassword',
    );

    expect(blindBoxAadHex(context)).toBe(v.aad_hex);
    expect(await avaultPublicKeyFingerprint(v.public_key)).toBe(v.fingerprint);

    const openedVector = await openBlindBox(v.box, blindBoxAad(context));
    expect(bytesToHexString(openedVector)).toBe(v.plaintext_hex);

    const plaintext = new TextDecoder().decode(bytesFromHex(v.plaintext_hex));
    const sealed = await sealExternalSourceConnectBlindBox(
      plaintext,
      { public_key: v.public_key, fingerprint: v.fingerprint },
      context,
    );
    expect(sealed.scheme).toBe(BLIND_BOX_SCHEME);
    const openedSealed = await openBlindBox(sealed, bytesFromHex(v.aad_hex));
    expect(bytesToHexString(openedSealed)).toBe(v.plaintext_hex);
  });

  it('generates 128-bit lowercase hex source ids and rejects bad context or fingerprint', async () => {
    const a = newExternalSourceId();
    const b = newExternalSourceId();
    expect(a).toMatch(/^[0-9a-f]{32}$/);
    expect(b).toMatch(/^[0-9a-f]{32}$/);
    expect(a).not.toBe(b);

    const v = externalSourceVector.blind_box;
    const validApproval = {
      nonce: base64ToBytes(v.context.approval.nonce),
      expiresAtUnix: v.context.approval.expires_at_unix,
    };
    const validContext = externalSourceConnectBlindBoxContext(v.context.name, validApproval);

    expect(() => externalSourceConnectBlindBoxContext('00112233445566778899AABBCCDDEEFF', validApproval)).toThrow();
    expect(() => externalSourceConnectBlindBoxContext('short', validApproval)).toThrow();
    expect(() =>
      externalSourceConnectBlindBoxContext(v.context.name, { nonce: new Uint8Array(8), expiresAtUnix: 1800000300 }),
    ).toThrow();
    expect(() =>
      externalSourceConnectBlindBoxContext(v.context.name, { nonce: validApproval.nonce, expiresAtUnix: -1 }),
    ).toThrow();

    await expect(
      sealExternalSourceConnectBlindBox('', { public_key: v.public_key, fingerprint: v.fingerprint }, validContext),
    ).rejects.toThrow();
    await expect(
      sealExternalSourceConnectBlindBox('ops_fixture', { public_key: v.public_key }, validContext),
    ).rejects.toThrow('fingerprint');
    await expect(
      sealExternalSourceConnectBlindBox(
        'ops_fixture',
        { public_key: v.public_key, fingerprint: '0'.repeat(64) },
        validContext,
      ),
    ).rejects.toThrow('fingerprint mismatch');
  });
});
