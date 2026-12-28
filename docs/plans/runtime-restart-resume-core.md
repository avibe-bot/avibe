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
- Keep Vibey's existing start receipt as the only restart-budget record. The
  checkpoint does not duplicate its count, process token, or response mark, so
  downgrade and later upgrade cannot choose between divergent budgets.
- Treat each native tool call as one exact effect. A committed success or error
  never regresses to a started/unknown state.
- Bound the durable effect projection to a 32-call tail that prioritizes the
  newest unresolved calls, with 256-character input and result summaries. The
  checkpoint also records aggregate counts and a digest of the full off-lock
  projection, so the SQLite write stays bounded even for long tool-heavy Turns.
  A future lost-generation adapter must still inspect native history; this
  compact tail is not a replacement effect ledger.
- Delete the checkpoint in the same transaction that makes the Turn terminal.
- Preserve Vibey's current transcript-resume behavior and restart budget.
- For OpenCode, enable only reattachment to a generation whose identity and
  protocol the existing adapter has proved still live. Recovery polls the
  existing generation and never submits the original prompt again.
- Automatic recovery is visible through the existing running status. It does
  not send a recovery chat message.
- Unsupported, corrupt, or unverified recovery evidence remains fail closed.
  A rejected live identity settles only after the adapter confirms that the
  exact restored native owner accepted interruption and its poll retired. An
  existing Stop then wins quietly; otherwise Avibe names the last observed step
  and asks the person to inspect it before retrying.
- Refused or unknown retirement keeps the Turn and its queue owned while core
  retries from the same start-receipt budget used by the three-restart rule.
  There is no second counter. At the shared limit, automatic takeover stops,
  one durable manual notice says that background work may still be running,
  and the Turn remains held until the person Stops it or the native owner ends.
  An already-pending Stop is dispatched immediately instead of waiting for a
  later recovery scan.
- An accepted native interrupt remains exact durable-in-process evidence while
  restored-task cleanup continues. If the first cleanup wait expires, the
  adapter confirms that the task ended and the active poll disappeared before
  core treats the owner as retired.

## Backend boundary

The shared coordinator owns recovery disposition and checkpoint persistence.
The Turn start receipt remains the single restart-budget owner. Backend
adapters own native liveness proof and progress projection. Turn settlement,
Run settlement, callbacks, outbound idempotency, and IM finalization remain
with their existing single owners.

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
- A refused live identity settles the Turn, honors a pending Stop, and releases
  queued input only after exact native interruption and poll retirement are
  confirmed.
- A refused retirement leaves the Turn and queued input owned until a later
  confirmation; an unconfirmed retirement exhausts the shared budget, emits one
  actionable manual notice across later Runtime restarts, and keeps the queue
  blocked until Stop or native completion releases it.
- Slow cleanup after an accepted interrupt is confirmed on the next retry
  without producing a false manual hold; an existing Stop runs immediately at
  the shared limit.
- A 400-effect projection writes a checkpoint smaller than 25 KB while its
  aggregate counts retain the full projection size.

## Non-goals

- OpenCode lost-generation continuation.
- Codex, Claude, or ACP continuation adapters.
- Schema migrations.
- Update confirmation or idle-update behavior.
