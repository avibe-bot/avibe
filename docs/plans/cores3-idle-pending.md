# CoreS3 pending results, storage contract

Base `9ce8543af1` includes #6887 (`fd64ae30e7`). Local storage proof for
idle draft 3.1. Integration follows the fallback PR, before route-v2.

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
  that set across morning. Only a future, positively established live completion
  can grant a daytime attempt. A notification tick cannot reconstruct it.
- Settle only a full drain matching the active connection, notification,
  playback, segments, source request and exact committed output revisions.
  Recheck under the same binding and SQLite writer. A notice, partial receipt,
  stale envelope or lost drain settles nothing. A new revision remains eligible.
- `storage/voice_hardware_setting.py` owns switch invalidation. A legacy
  switch round trip restoring the same wall-clock stamp cannot be proved by
  the stamp. This case blocks idle negotiation until independently fenced.

Next slice: use the existing verified `DeviceSessions._bound` transaction
(Store flock before SQLite, checkout outside the flock). Replace the memory
window at reservation, projection and drain. Reuse the existing sentence
projection and current envelope owner. Never infer a live opportunity from a
notification tick alone. No session, IPC, transport or UI edits in this slice.

The caller supplies the existing speech projection over the eligible outputs.
The result carries transient parts and exact covered keys. The active envelope
must come from the current connection owner, never from the receipt itself.
The projection and entire receipt are rechecked at settlement. A lost receipt
allows a full retry. A change of presentation name does not change a revision.

`tests/test_device_pending.py` exercises real Store writes, old replacement,
process exits, reopened SQLite, binding and switch changes, lost receipts,
output edits, mixed-source refusal and bounded retention. Existing receipt
tests only cover a live launch, so a lost post-commit tick could otherwise
silently discard an eligible reply.
