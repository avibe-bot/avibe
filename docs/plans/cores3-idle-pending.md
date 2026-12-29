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
  same writer transaction. Optional metadata failure rolls back its savepoint
  and never rejects a valid submission. Keep the latest 128 requests, protecting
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

The next checkpoint integrates the draft 3.3 idle negotiation, owner takeover,
commit-scoped live opportunity and completion notices. The first checkpoint
retains the legacy hello and wire behavior.
