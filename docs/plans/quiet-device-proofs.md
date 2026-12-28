# Quiet recognition of personal sign-ins

A later confirmation must not surprise the owner on every restart. Learn a
separate proof beside a sign-in now; never consult it for access. No change to
what an owner, member, viewer or guest sees, or to the ID of any device.

- At successful OAuth callback or an authenticated top-level visit, look at
  the proof cookie under an optional, zero-timeout writer. Bind to the current
  personal pairing generation, subject and confirmed role. Ordinary requests
  and startup have no proof work beyond the additive schema migration.
- Keep only a keyed digest. No proof in a session cookie or public query. The
  nullable link points from a session to an independent proof, not vice versa.
  Carry by presenting the cookie again, never by installation or device ID.
  Limit all records to 100 per person and pairing, reclaiming ended proofs
  before any live one. Old Desktop versions cannot keep a proof: count
  their callbacks instead of enrolling on each one.
- A Desktop callback with `X-Avibe-Device-Proof: 1` marks a new or reused
  proof as app-held. A changed address ends only cookie-held proofs. At
  logout the exact value `keep` retires a session, not the proof. Neither
  header grants access or changes the sign-in's lifetime.
- Follow explicit sign-outs, pairing retirement and owner changes; not
  expiry or provider retirement. Isolate optional writes from sign-out.
  This failure policy is for measurement **only**, not future enforcement.
- Verify: callback and navigation through HTTP, sign-out scopes including
  expired sessions, two subjects, rollback, model-based lifecycle and negative
  controls, private storage, lock contention and unchanged ordinary SQL cost.
  Prior tests exercise session cookies and device IDs, neither of which would
  detect a misbound, leaked, stale or repeatedly issued proof.
