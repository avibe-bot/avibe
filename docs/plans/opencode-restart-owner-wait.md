# OpenCode restart: wait for an unrecognised owner (#6589)

A V2 session can report idle while an old prompt remains in its inbox. Sending the
next prompt to that session can execute both. The full retirement proposal is
preserved on `feat/runtime-restart-retirement-full` at `2ee7423309`.

- [x] Before attaching a writer, compare the poll's native session and generation
  with the checkpoint. Record the refused poll in the owning Turn's start receipt
  under the delivery writer lock. A matching restore takes no write
  lock. The old same-session decimal task id provides no generation evidence.
  Record the wait notice after delivery. A restart retries an undelivered notice
  and resumes observation, with no abort, attempt budget or reminder. Resolve
  the original Delivery room again on every send, including held retries. If
  the room cannot be proved, persist locally without sending to the main chat.
- [x] Observe an existing generation only. Require readable inactive status and
  an empty V2 inbox, including after process loss. Missing evidence keeps the
  queue closed. No observer launches a server, consumes inbox work or sends input.
  A clean shutdown records a confirmed exit for a generation with outstanding
  work in a separate atomic `.stopped` file. An absent record is not proof.
  On a cold controller, require proof that the recorded process owns the listener
  before creating a temporary authenticated client.
  Ordinary adoption can stop processes and rewrite records; observation never
  adopts or binds a generation. Read the inbox first, then check status so a
  prompt moving out of the inbox cannot look finished. After a proven exit with
  no possible replacement, read the session and inbox in one read-only
  SQLite snapshot. A missing or unreadable store is not proof. This checks the
  recorded Avibe generations, not unrelated clients that share the same store.
  The [V2.0.32 inbox migration](https://github.com/anomalyco/opencode/blob/843a6c514e606b436a7fe713422ace0a93ad3d61/packages/core/src/database/migration/20260812181746_session_inbox.ts)
  defines `session_inbox.session_id`. The [inbox implementation](https://github.com/anomalyco/opencode/blob/843a6c514e606b436a7fe713422ace0a93ad3d61/packages/core/src/session/inbox.ts)
  removes delivered and cancelled rows, so any row for this session means pending work.
  Clear a confirmed original generation's marker before the Turn transaction
  removes its matching poll and starts the successor. Never clear a replacement.
  A proven end releases the queue with the existing no-terminal-result failure.
  Leave any answer in native history. Replaying answers is a separate change:
  it needs the full final-message route, including the send-only re-ask.
  A person's Stop may interrupt a verified original
  process before adoption. Once adoption has declined a live process, leave it
  alone and isolate the session instead. Never interrupt a replacement.
- [x] The ordinary Turn terminal transaction is the release point. A person's
  Stop can release without proof. In that case retire the old native binding and
  record its id as abandoned in `runtime_records` in the same transaction as
  settlement. Use the existing delivery queue. Reject stale native selections
  and writes, including after a restart. Tell the person old work may still run.
  An exact Run cancellation, archive of the owning Turn and backend disable are
  explicit stops. Persist the Run cancellation and callback choice before release.
  Both recovery entries consume a persisted person Stop under the same Stop lock
  before starting passive observation. Refresh and credential rotation
  leave the wait intact; a backend drain owns successor scheduling.
- [x] Exercise the production facade and SQLite with a shared V2 inbox, a legacy
  poll, duplicate recovery, unavailable evidence, Stop racing observation, and
  shutdown.
- [x] Review the exact change against the project checklist before handoff.
