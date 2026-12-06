# Code pairing v2: one binding invariant (redesign note)

Status: reviewed (sesz4wdebjxxf, 2026-12-06, conditions folded in); implementation follows (PM decision A, 2026-12-06). Replaces the
"revocation list" guarantee in `voicebox-pairing-v2.md` after three review rounds found the
same class ("an unpaired key returns") through different members.

## The only invariant

**A binding comes into existence only when the authenticated instance Owner types, in this
instance's Settings, the six digits a device is showing, and it names exactly the public key
of the request that was shown those digits.** The plugin honors one key: the current binding's.

Everything else is either a consequence or a non-goal:

- A key that is not the current binding gets nothing but the ability to *ask* for a code. That is
  true of a never-seen key and of a key that was unpaired a moment ago; they are deliberately the
  same case. Asking yields a code shown on the asker's own screen, which grants nothing unless the
  Owner types it. So "an unpaired key can ask again" is not a breach: the old device simply shows
  a fresh code, as a new device would (also what Miao users expect after Unpair).
- Therefore no revocation list, no `410 revoked`, no "never even as a request" promise. The
  firmware keeps handling a `code` answer as "show it"; its `revoked` branch becomes unused.
- No identity rotation. The instance key changes only on an explicit Owner reset (below).
- Firmware: a `code` answer clears its local "bound" mark and is shown; the `revoked` branch is
  removed.

## Writers (for the test matrix and reviewers)

Every writer of the state file, and what it may change. **No writer other than `redeem` can
turn `binding` from absent into present.**

1. `claim` writes pending requests (key, request ID, counter, peer, code hash) and, for the bound
   key only, `binding.counter`. With a binding present it answers `bound` to the bound key and
   `occupied` to any other key and files no request.
2. `admit` (voice) changes only an existing binding's `counter` and `confirmed_at`, for the bound
   key with a higher counter.
3. `redeem(code, bot)` (Owner, via the host) is the only writer that creates `binding`. Under the
   state lock it matches exactly one live code, copies that request's key and counter and drops
   every pending request; its failure branch only counts failures and may kill live codes.
   Hence: while a binding exists, `requests` is empty.
4. `unpair(binding_id)` (Owner) removes the binding conditionally and bumps `generation`.
5. `target(bot)` changes `binding.bot` of an existing binding while the listener is stopped.
6. `reset_requests` (listener start and stop) drops pending requests and codes.
7. Creation of state and identity (listener start, under its lease) and `reset` (below).

Trust boundary: the local OS account that owns the pairing directory can edit or restore files
directly; that is equivalent to rollback and out of scope.

## State and identity integrity

The state file is the authority. It records `identity_fingerprint`, the SHA-256 SPKI fingerprint
of the instance key it was created with. Each operation (including `status`) classifies the pair,
afresh every time, under the state lock:

| State file | Identity | Meaning |
| --- | --- | --- |
| absent | absent | Fresh: the next listener start creates both. |
| present, fingerprint `null`, nothing ever held | absent or partial | Creation interrupted before publication: the next start may finish creating the identity. A `null` state that holds a binding, requests or a bumped generation is **unavailable**. |
| present, fingerprint matches | key fits certificate | Normal. A key that no longer fits its certificate is **unavailable**. |
| absent | present | **Unavailable** (state lost). |
| present, fingerprint set | absent or different | **Unavailable** (identity lost or replaced). |
| unreadable JSON | any | **Unavailable**. |

Unavailable is a persistent condition: every operation refuses with `state_unavailable` and
`status` reports it. A transient read error (for example `EIO`) fails only that operation with
`state_io` and never offers a reset. Nothing silently starts from an empty state or rebuilds an
identity that was ever published.

**First creation is crash-consistent.** Under the listener lease and the state lock: write the
state with `identity_fingerprint: null`; create the identity (resuming a surviving complete key);
write the fingerprint back; only then write `listener.json`, so a descriptor is shown only for a
recorded identity.

**Reset pairing** (Owner, `v2_service.reset`) is available only while the state is unavailable
(the Settings entry appears only then, behind a confirmation). It takes the listener lease (so it
cannot race a start; a running listener refuses it with `stop_listener_first`), then the state
lock, re-checks that the state is still unavailable, and deletes the identity, then the state
file. An interrupted reset leaves the pair unavailable, so pressing it again completes it. Every
device must then receive the new address and pair again.

**Backups:** restoring a backup of the pairing directory restores the pairing it recorded,
including a binding removed later. Stated in the user documentation and plugin README: after
restoring, review the paired device in Settings and Unpair if needed. Defending against rollback
needs external monotonic storage; not in scope.

## Kept unchanged

Counter-based replay protection while a request or binding exists (claim and voice share one
high-water mark; redemption carries it into the binding; after Unpair the old mark is gone, which
is harmless because signatures are only ever readable inside pinned TLS); signatures bound to the instance fingerprint (cross-instance
protection); canonical base64url everywhere; one pending request per network peer, at most 8;
code rotation, single use, five-failure lockout; codes only in listener memory; pinned TLS;
conditional unpair.

## Test matrix (one invariant, every member found so far)

Assert after each scenario: `binding` is either absent or holds exactly the key the Owner
redeemed in that scenario, and an unredeemed key never reaches `bound` or a voice upgrade.

| Member | Scenario |
| --- | --- |
| unpair then ask | the unpaired key claims again (same and new request ID): gets a code, not `bound`; voice refused |
| noncanonical spelling | an alias of the bound key: refused before any state is read |
| concurrent unpair / claim / redeem | threads interleave; a binding exists only for the redeemed key |
| request / binding interleaving | a request filed just before redemption by another key is dropped with the redemption |
| counter regression | a stale counter for the bound key: refused for claim and voice |
| restart | listener restart and store reload between every step: same conclusions |
| other instance | a code or signature from instance A means nothing in B |
| state deleted while running | every operation reports `state_unavailable`; no code, no bind, no voice |
| state unreadable | same as deleted |
| identity deleted, state kept | no silent rebuild; `state_unavailable` |
| identity replaced by another instance's | fingerprint mismatch; `state_unavailable` |
| crash between creating state and identity | the next start completes creation; no reset needed |
| reset racing a start | one of them is refused; never a half state |
| transient read error | that operation fails with `state_io`; status never offers reset |
| cross-process | listener process claims while the host process redeems and unpairs |
| reset pairing | identity changes; old signatures fail; a device paired again only through a new code |
| rollback (documented boundary) | restoring an older state restores its binding; the test records this as the stated behavior |

## Non-goals

Physical extraction of a device key; rollback of the pairing directory; an attacker with eight or
more LAN addresses or ARP spoofing contesting request slots (Owner recovers by turning the
connection point off and on; residual, documented).
