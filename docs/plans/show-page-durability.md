# Show Page Git Checkpoints

Issue: [#669](https://github.com/avibe-bot/avibe/issues/669)

## Goal

Make Show Page workspaces durable without relying on agent behavior. Avibe owns a
native Git repository outside the served workspace and converges its `main`
branch to the existing worktree at each session turn boundary.

## Design

- Resolve the checkpoint Git binary through one seam: vendored first, then a
  macOS-CLT-aware system lookup, otherwise degrade without blocking Show Pages.
- Lazily adopt only existing workspaces into external gitdirs under
  `~/.avibe/show-git/`; write the workspace `.git` pointer only when Avibe owns
  it, and use shadow checkpoints beside user-managed repositories.
- Subscribe in the controller to `turn.start` and `turn.end`; project checkpoint
  lifecycle from the shared inbound/terminal turn chokepoints every backend and
  source traverses. Existing Workbench and streaming dispatch events remain for
  their UI/cancellation lifecycle, while context-local state makes overlap
  idempotent. Terminal authority is recorded before delivery, then the checkpoint
  runs after delivery/persistence and before the event loop can start the next
  gated turn. Checkpoint paths never create Show Page workspaces.
- Isolate every platform Git invocation from ambient Git environment, global
  configuration, signing, hooks, and automatic GC.
- Self-heal only provably Avibe-owned or dangling state, bound retained history,
  keep static dot-path denial strict while preserving Vite dependency assets on
  the hardened runtime proxy, and publish ownership-gated Git guidance from the
  running checkpoint service's capability state. The service sets it at startup
  and refreshes it after a Git Runtime repair.

## Local checkpoint retention

The bundled Git cannot run `remote`. Fixing just that probe would activate a
one-root rewrite on machines where it had never succeeded. The independent
no-rewrite fix landed in #5478. Retention is a separate policy:

- Record main before maintenance. A successful post-turn snapshot schedules
  maintenance after ten quiet minutes on that page. Deadlines use monotonic
  time on a single separate worker; activity cancels queued or active work,
  not the foreground links or snapshots. Retry after the next completed turn.
- Interrupt expensive reads and both packs, never a ref transaction. Reap the
  isolated Git group and remove only its identified temporary pack files before
  admitting deferred work in order. Before publication keep both original refs;
  after publication retry outstanding cleanup even below the normal thresholds.
  Check idle scheduling, repeated interruption, shutdown, foreground latency,
  preserved history, unrelated files and eventual cleanup in isolated tests.
- Skip maintenance when space cannot be measured or free bytes are below the
  gitdir size plus the larger of 25% and 64 MiB. Retry at a later post-turn
  checkpoint. Pack loose versions losslessly before deciding what to keep.
- Keep the newest consecutive main checkpoints that fit 500 commits and an
  estimated 200 MiB of distinct Git objects, always keeping the newest five
  when available. Rewrite only if some older checkpoint must go. Do not trim
  published or merged histories. Never delete unrelated refs or check out files.
- Build the retained chain oldest first, reusing trees, messages, identities and
  both timestamps. Publish main and its recovery anchor together, checking the
  old tip. A pre-publication failure leaves the original chain recoverable.
- Commit IDs change when ancestry changes. `vibe show status` stores no ID;
  restore points reference context versions, not Git. The Show Pages Skill owns
  the native Git restore path and guidance for an unavailable ID. Never silently
  pick another version. No new database, CLI restore command or mapping table.
- Check both caps, minimum retention, metadata, unrelated refs, anchor failure,
  remote detection and restore from a rebuilt chain on isolated repositories.
  The object budget is not a physical disk limit: metadata, other refs, packing
  and the latest five can keep the gitdir larger. No live repository migration.

## Validation

- Focused unit coverage for resolution, adoption/ownership, checkpoint
  semantics, repair, pruning, event wiring, and Git environment isolation.
- Route coverage for private/public runtime proxy and static fallback boundaries.
- Incus edit/overwrite/restore/forward-commit verification remains an
  integration-pass check after the coordinated milestone lands.

## Integration Follow-up

The first implementation attached lifecycle publication to the known transport
paths, so background Agent Runs, scheduled tasks, and watch callbacks could reach
the backend without checkpoint events. The follow-up closes that architectural
gap at `SessionTurnManager.on_running` / `on_terminal_result`, after the runtime
gate and at the authorized terminal output respectively; controller delivery
completion executes the post-turn checkpoint. `MESSAGE-DELIVERY-006` enumerates
every current turn entry point against this shared contract.
