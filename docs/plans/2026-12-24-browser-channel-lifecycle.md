# Browser channel lifecycle before release (#6212, items 1–3)

A UI reload can serve pages from two processes. It must not create two browser listeners. Move the dedicated loopback/LAN listener and browser registration into the **Controller service lifetime**, under the normal instance lock. The dedicated ASGI app keeps its ingress checks and private IPC. Neither UI process publishes browser identity or endpoints; ordinary non-browser status heartbeat stays separate. The Controller can register HTTPS identity even if no local interface qualifies or its listener cannot bind. No independent browser lock, candidate worker, or acknowledgement protocol.

Every operation captures its **scope + saved decision + Controller incarnation**. Scope is the verified instance/binding/epoch. Off and On change the saved decision; a same-decision restart changes the incarnation. Allocate the latter before opening browser IPC under the existing lock, in one SQLite writer. Use one `state_meta` record with a monotonically increasing per-binding sequence and active/stopped state, not PID or time. A captured context never gets replaced by a process global.

| Role | Start and handoff | Stop, crash and late work |
| --- | --- | --- |
| Controller | Install its incarnation after SQLite is ready, then expose private IPC. Start local listeners only when the saved On and origin are eligible. A successor atomically replaces the old incarnation before accepting work. | Stop admission and mark only its own incarnation stopped when possible. Close its own sockets; ordinary lock release is unchanged. A crash record is not a health signal. The next startup replaces it without waiting on a former executor. |
| Web UI | Pin the scope/decision when mounting the relay/HTTPS adapter. For each new request to that stable endpoint, select a healthy Controller incarnation and carry it through IPC, response and background work. Reload may overlap for pages. | Cancel streams by their own ID. An operation or stream admitted by A cannot switch to B. The final fence also applies to protected output not yet admitted for send. |
| Local listener | Pin the full context at app creation. Register only sockets that this listener has bound and still accepts. New requests to an older app use that app's context. | Stop admission, close its sockets, abort its own streams. The join is resource cleanup. An old app surviving it refuses new requests on Off, reopen or a same-decision Controller replacement. |
| Worker | Capture context and exact registration/credential/link or request/connection ID before enqueue. Check at admission and final send. Compare in the same writer that mutates the database or receipt file. | Cancellation is not proof of exit. Late auth success or rejection after replacement can neither touch nor revoke; a new admission rechecks account authority. Only a current definitive rejection can revoke the credential it checked. |

Remove first-attach blanket cleanup. Status and cancel check durable grant state first to retain accepted/recovered results. A temporary offer is actionable only on its exact live connection and, if it has none, is treated as expired immediately; live offers keep the current five-minute deadline. Detach cleans by its own connection ID. An existing Controller maintenance tick can remove expired request rows (including `chat_title`) in bounded batches; it cannot touch grants, receipts, or user waits. Parked holds and accepted-reply recovery retain their scope/Turn/decision rules. Off stays a single revocation transaction; already admitted sends retain #6160 semantics. Unknown scope or unavailable proofs fail closed and retry.

**Manifest ordering.** One Controller publisher sends full endpoint snapshots with increasing sequence, or identity-only registration when endpoints are unavailable. Confirm identity-only neither overwrites nor renews any endpoint lease. Timeout or crash can leave an earlier PUT in transit despite local serialization. Reuse a verified account API CAS if it fences both kinds of writes, including old retries; never let an old worker refetch a newer version and resubmit. Otherwise compare `(binding, Controller sequence, publish sequence)` atomically in the existing account record; only same-sequence/same-payload retries are idempotent. A stale-sequence refusal must have a distinct code and never clear a local receipt as a binding conflict would. Writes to the local receipt also require the original context. Restored local state cannot reset the account sequence. After Off or crash, previous candidates may age out; local admission is already closed. Account-side ordering and lease behavior are unverified release prerequisites.

**Acceptance.** Use disposable real processes. (1) Overlap UI reload: one unchanged listener and advertisement. Crash with an endpoint PUT delayed: the successor wins, stale refusal preserves the receipt, and HTTPS identity can register without touching an endpoint lease. (2) Delay old auth and cleanup through a same-On restart: newer offers and credentials stay intact; fresh verified rejection still works. Old offer status/cancel act expired, accepted grant recovery works, and bounded maintenance removes expired title data. (3) Leave an old listener accepting through same-decision replacement and Off→On: new requests to the old app and late frames are refused. Verify normal hold recovery, atomic Off/retirement and no browser listener or registrar on a release-gated upgrade.

Keep `release_ready` false. No extension permission, signing, key-custody, legacy path or UI follow-up change in this design.

The ordered registration contract is implemented by `avibe-backend#558`. The
instance sends `controller_generation` and `publish_sequence` on every new
registration. `stale_publication`, `publication_conflict`, and
`publication_sequence_required` leave the local receipt intact. A transport
retry uses the original payload and is still subject to that Controller's
local fence. Deploying the account-service contract and exercising the delayed
PUT against it remain prerequisites to opening the release gate.

Each startup also allocates a random local incarnation ID. An out-of-database
checkpoint next to the SQLite file proves that the preceding local allocation
matches before a new Controller can publish. A supported offline SQLite restore
stamps a separate witness before swapping the file; replacing the image with
an older copy also breaks the checkpoint comparison. Neither the checkpoint
nor the restore witness is part of a SQLite backup. A definitive ordering
refusal stops publication and latches the pairing in that checkpoint, with an
independent SQLite fallback if the config lock or checkpoint write fails. A
pending marker created outside SQLite before the PUT also blocks a later sender
if the first process died or neither refusal write committed. A live sender
holds the existing registration lock until it has handled the reply. Restart,
Off/On, and retry will not clear an unresolved marker. The owner can still turn
access off.

Recovery uses a verified new pairing. Runtime authentication uses the new
device secret. The first registration in the new pairing is identity-only;
when an old account binding is known, the endpoint must return a different
binding before the checkpoint can resume publishing local addresses.
Preserving the same pairing through a deliberate rollback of the whole machine
would need a server-side atomic claim. Keep that as a future #6212 option;
never guess the account watermark or send an unsequenced retry.

A Controller publishing a loopback port sends its current LAN list even when
empty. An HTTPS-only registration omits both endpoint fields. A LAN listener
leaves the advertised set before any wait for socket teardown.
