# CoreS3 pending results, storage contract

Base `9ce8543af1` includes #6887 (`fd64ae30e7`). Local storage proof for
idle draft 3.2 (PM decision, December 29, 2026). Integration follows the fallback PR, before route-v2.

- `packaging/avibe-device/avibe_device/v2.py` and `continuity.py` own the
  optional `target_revision` in `v2.json`. Under the existing flock, a
  verified binding keeps its revision through ordinary writes. A target
  change or missing witness requires a fresh random revision. Before atomic
  replacement, link the staged inode into the inactive witness slot and sync
  the directory. Keep the current slot until the replacement is durable.
  Only a link to the current file attests its revision. Legacy replacement,
  missing evidence or unsupported links withhold recovery. Pairing remains
  authoritative in `v2.json` alone.
- `storage/device_pending.py` uses one bounded `state_meta` value for CoreS3.
  Its scope is the confirmed binding, generation, target revision, Bot and
  agent. The existing Surface request and original Delivery own identity
  and lifecycle. Only newly created reservations enter the window, in the
  same writer transaction. An optional metadata failure can degrade to Web
  only if its savepoint rolls back and the physical outer transaction remains
  live. If SQLite aborts that transaction, admission fails and no handoff is
  acknowledged. Keep the latest 128 requests, protecting
  the active envelope. No output body or independent dispatch queue is stored.
  Both creation and consumption require a served post-cut epoch. The official
  restore gate rejects those snapshots before publication.
- Rebuild from `surface_text._status` and `_output_page` under the verified
  binding. Only successful terminal, complete, attributable and playable
  output contributes to the count. A missed notification needs no repair.
  Every durable entry defaults to awaiting wake. A recovered result stays in
  that set across morning while eligible. Read `session_turns.terminal_at`
  for the accepted Turn in the same snapshot. The age must be in [0, 24h).
  Missing, malformed, timezone-free or future instants withhold both speech
  and badge. Recheck at drain. No restart, reconnect, edit or 08:00 boundary
  restarts the clock. The original Delivery and Web result remain intact.
  Only a future, positively established live completion
  can grant a daytime attempt. A notification tick cannot reconstruct it.
- Settle only a full drain matching the active connection, notification,
  playback, segments, source request and exact committed output revisions.
  Recheck under the same binding and SQLite writer. A notice, partial receipt,
  stale envelope or lost drain settles nothing. A new revision remains eligible
  only inside the original Turn's retention period.
- `storage/voice_hardware_setting.py` deletes the window in the same SQLite
  transaction as switch-off. `vibe/ui_server.py` calls the plugin for target,
  bind and unpair under the instance change lock. `v2_service.py` delegates
  these operations to Store without a SQLite writer. Publication of the new
  binding or revision invalidates the old scope immediately. The next eligible
  reservation replaces the stale window. No cross-store transaction is needed.

## Required text for the integration PR

Observable switch, binding and version changes conservatively invalidate
pending speech. Accepted limitation in draft 3.2. If v3.2.14 turns voice off
and back on, restores the exact original stored timestamp and leaves no other
observable change, a previously completed result may still be eligible for
speech within 24 hours of its durable completion. Speech may repeat. The
request cannot be resubmitted and the work cannot run again. The fixed-clock
fixture demonstrates this counterexample. This change adds no migration,
trigger, compatibility policy change or downgrade detector.

## Integration

Next slice: use the existing verified `DeviceSessions._bound` transaction
(Store flock before SQLite, checkout outside the flock). Replace the memory
window at reservation, projection and drain. Reuse the existing sentence
projection and current envelope owner. Never infer a live opportunity from a
notification tick alone. No session, IPC, transport or UI edits in this slice.

The caller supplies the existing speech projection over the eligible outputs.
It must classify each unreceived revision in page order as covered or skipped.
Only empty `spoken_text` may be skipped. Missing, duplicate or mismatched
keys, incomplete pages, budget failures and temporary unavailability withhold
the whole result. Only covered keys settle. A skipped link edited into prose
can become audible. A vanished request or broken carry refuses settlement.
The active envelope
must come from the current connection owner, never from the receipt itself.
The projection and entire receipt are rechecked at settlement. A lost receipt
allows a full retry. A change of presentation name does not change a revision.

`tests/test_device_pending.py` exercises real Store writes, old replacement,
process exits, reopened SQLite, binding and switch changes, lost receipts,
output edits, mixed-source refusal and bounded retention. Existing receipt
tests only cover a live launch, so a lost post-commit tick could otherwise
silently discard an eligible reply.

## Managed integration checkpoint

Base `248fa03837` includes fallback #6946 (`ee51d5ee9a`). The managed
reservation, recovery and receipt paths now consume the durable window. The
production projector supplies exact covered/skipped keys; the test adapter is
removed. Fresh admission still acknowledges handoff when optional retention
fails. Recovery checks run in a worker with the read-only pool. A local 128
expired-entry sample issued 903 statements in 71.8 ms, including the keyed
status lookups and one terminal timestamp query per entry. No output page or
write was executed. No eviction optimization follows from that sample alone.
The isolated managed child test changes the actual listener launch, rebuilds
the owner, opens a new signed TLS connection, captures silence first, speaks
the existing result and durably settles its revision. No second Bot input.

The first checkpoint follow-up shares a bounded writer-acquisition retry
between admission and drain. Only actual SQLite BUSY at BEGIN IMMEDIATE is
retried; the connection and Store flock are released between attempts. Each
attempt checks its current owner and scope again. Drain uses the earlier of
the remaining playback/IPC deadline and a two-second local retry ceiling.
The deadline bounds writer admission; an acquired writer that validates the
complete drain commits its receipt even if the deadline passes during that
short operation. A real write or commit failure still fails. Failure ends
only the attempted envelope and never claims a heard result.
Open finishes its read transaction before publishing under the Store flock.
A cancellation before publication retains the previous owner; cancellation
after publication removes only its own candidate, even if a newer owner has
already won. The listener's existing playback and acknowledgment budgets
are unchanged. The same rules apply to an exact retry across a managed
launch: an eligible unfinished request may confirm its existing handoff,
without creating another Delivery or settling any pending output.

The next checkpoint integrates the draft 3.3 idle negotiation, owner takeover,
commit-scoped live opportunity and completion notices. The first checkpoint
retains the legacy hello and wire behavior.

### Managed checkpoint review follow-up evidence

The reviewed base `61619c27f893fc7b50d045c9074d5837473080fa` had two
findings classes: actual drain writer contention and failed/cancelled open
publication. Running the new focused consumers against that exact detached
checkout reproduced five failures (one passing superseding-owner control):
real `SQLITE_BUSY` at `BEGIN IMMEDIATE`, an envelope left active after a write
failure, a failed presentation read replacing the old owner, cancellation
before publication replacing the old owner, and cancellation after
publication leaving an orphan candidate. The revised owner passes all these
consumers. The drain tests use a separate physical SQLite writer and pause
only after the failed attempt gives up its connection and flock. Releasing it
before the next attempt settles exactly once; keeping it held through the
local or IPC deadline, unpairing, or replacing the owner cannot settle. The
managed restart test now sends an actual matching wire drain while another
connection holds the writer, then observes the retry and the next capture
only after the real receipt is accepted. A fixture-only SQLite RAISE(ROLLBACK)
proves that a lost outer writer cannot acknowledge work. No schema or trigger
ships.

Combined local verification, with the real codec available: 231 passed, zero
skips/failures. Suites: `test_device_pending`, `test_device_session_receipts`,
`test_device_session_e2e`, `test_device_session_controls`,
`test_device_session_contention`, `test_device_slow_budget`,
`test_device_host_compatibility`, `test_device_pairing_v2`. This includes the
real managed legacy/retarget/playback consumers. Their assertions now read
actual durable scope and settled output revisions. The previously observed
premature greeting disconnect did not recur. Ruff and whitespace checks
pass. No idle negotiation is enabled by this checkpoint.

The follow-up review of `9dbdf7d35278945161de0b3b1be0bf8b8d0f9935` closed the
writer contention and open cancellation findings, but identified a related
receipt deadline defect: the host could roll back a verified matching drain
after its SQLite mutation solely because the admission budget had elapsed.
The orchestrator diagnosed the full receipt-admission chain. The narrow fix
removes that post-write clock check. The deterministic consumer on the
reviewed head reproduces one failure and one pre-expired control success.
It invokes the real receipt writer, observes its exact revision in the open
transaction, advances the clock beyond the deadline and verifies the committed
revision after transaction exit. The pre-expired control refuses to enter the
receipt write. The write retry, playback/ACK budgets, admission of new work,
lock ownership and real SQL failure behavior are unchanged.
