# Protected Vault recovery service

The previous single-call setup cannot bind a fresh assertion to the completed root. An existing Vault must also be able to change its recovery copy without changing the Passkey, and replace a lost Passkey without changing that copy. No recovery secret, PRF output, or plaintext enters the daemon. The recovery public key is not a WebAuthn factor.

## Change contract

Reuse the database-backed Passkey Change slot and writer reservation. Bind each transition to the Owner session, origin, host, operation, expiry and live state. On commit, recheck the entire root and protected record snapshot, verify proofs, preflight the serialized envelopes and update them with the setup record in one transaction. Never rewrite encrypted data or DEKs. Preserve provenance for same-factor edits; replace it on credential replacement. The existing one-time Standard upgrade attestation remains distinct. No schema migration. Gate writes on explicit packaged sandbox support, with the allowlist empty until promotion.

## Backend acceptance

- Check independent sandbox vectors and domain separation; old tests only exercise WebAuthn rotation.
- Drive real management routes through empty and populated Vault lifecycles. Verify paper-key continuity, subsequent Passkey authority, provenance, invalidation and rollback. Ordinary setup tests cannot detect a credential swap or a stale root across human steps.
- Exercise missing capabilities, wrong sessions/roles, competing ceremonies, changed samples and oversized extra fields. Existing tests cover only portions of these paths.
- Before enabling, separately exercise the promoted sandbox with hardware. Tag equality is not daemon attestation of a local unwrap.
