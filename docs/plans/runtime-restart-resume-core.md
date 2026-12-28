# Runtime Restart Resume Core

## Problem

A Runtime restart can cut an accepted Turn while its backend is still producing
output or running tools. Today Vibey can continue that Turn from its committed
transcript, while OpenCode can reattach a surviving native generation. These
paths need one durable recovery contract so later backend adapters can make the
same safety decision without replaying an accepted prompt or a committed tool
effect.

## Change contract

- Keep the logical Turn, Deliveries, Runs, callbacks, and finalization owners
  unchanged across automatic recovery.
- Persist a versioned `turn_resume_checkpoint` in the existing
  `runtime_records` table. Older releases ignore the new record type.
- Treat each native tool call as one exact effect. A committed success or error
  never regresses to a started/unknown state.
- Delete the checkpoint in the same transaction that makes the Turn terminal.
- Preserve Vibey's current transcript-resume behavior and restart budget.
- For OpenCode, enable only reattachment to a generation whose identity and
  protocol the existing adapter has proved still live. Recovery polls the
  existing generation and never submits the original prompt again.
- Automatic recovery is visible through the existing running status. It does
  not send a recovery chat message.
- Unsupported, corrupt, or unverified recovery evidence remains fail closed.

## Backend boundary

The shared coordinator owns recovery disposition, checkpoint persistence, and
restart observation. Backend adapters own native liveness proof and progress
projection. Turn settlement, Run settlement, callbacks, outbound idempotency,
and IM finalization remain with their existing single owners.

OpenCode checkpoints project assistant progress and exact tool-call states from
native messages. This PR does not use that projection to continue a lost native
generation; it records the evidence required by the later lost-generation
adapter.

## Validation

Behavior coverage must prove:

- Vibey retains its current in-place transcript resume, restart limit, queue
  ordering, and single settlement behavior.
- A surviving OpenCode generation resumes at model output, running tool, and
  committed tool-result cut points without another prompt submission.
- A committed fake effect remains counted once.
- Recovery emits one final result and no recovery notification.
- Terminal Turn settlement removes its checkpoint atomically.

## Non-goals

- OpenCode lost-generation continuation.
- Codex, Claude, or ACP continuation adapters.
- Schema migrations.
- Update confirmation or idle-update behavior.
