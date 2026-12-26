# Same-passkey Protected Vault copies: backend boundary

A synced credential can authorize on two devices without producing the same PRF bytes. Permit an owner to append one wrap of the existing VMK, never to replace the primary or a prior wrap. This backend ships with no approved pairing build. A separately reviewed full pairing content pin, sandbox unlock support and client rollout must precede enablement.

- Keep ordinary sandbox policy separate. Bind each pairing assertion to the dedicated origin and parent RP, session, transaction, role and challenge. Only ciphertext and public evidence cross the daemon. No VMK, PRF, private keys or derived keys belong here.
- Reserve the existing SQLite writer for each transition; never span HTTP calls. Serialize competing enrollment, reset, upgrade and rotation. Recheck setup provenance, unanimous root, item count, matching factor and metadata-only sample before staging and commit. On integrity failure roll back the transition and commit only scoped cleanup before reporting conflict. Status observes one read snapshot; an old root alone cannot prove failure.
- Reuse the rotation splice across every Protected record and extra field. Preserve setup provenance or absence. Rotation accepts known prior copies but cannot carry them to a new credential. No schema migration, deletion operation or new factor.
- Accept only bounded owner diagnostic categories, not client event names or identifying details.

Verification: use synthetic signed HTTP ceremonies and fixed interop bytes. Existing single-device rotation tests cannot detect role disclosure, stale cancels, WAL reads during a late commit, counter races or a partial append. Check stored rows and transaction rollback, not just response codes. The authorization inventory guards new paths; negative audit cases check the persisted payload and absence of rows. Real-device PRF parity, historical-bundle rollback and deployment integrity remain separate release gates.
