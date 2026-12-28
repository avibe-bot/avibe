# OpenCode restart: wait for an unrecognised owner (#6589)

A V2 session can report idle while an old prompt remains in its inbox. Sending the
next prompt to that session can execute both. The full retirement proposal is
preserved on `feat/runtime-restart-retirement-full` at `2ee7423309`.

- [x] Before attaching a writer, compare the poll's native session and generation
  with the checkpoint. Record the refused poll in the owning Turn's start receipt
  under the delivery writer lock. Only the first writer announces the wait. A
  restart resumes observation, with no abort, attempt budget or reminder.
- [x] Observe an existing generation only. Require readable inactive status and
  an empty V2 inbox, including after process loss. Missing evidence keeps the
  queue closed. No observer launches a server, consumes inbox work or sends input.
  A clean shutdown records a confirmed exit for a generation with outstanding
  work in a separate atomic `.stopped` file. An absent record is not proof.
  On a cold controller, inspect the recorded server through a temporary client.
  Ordinary adoption can stop processes and rewrite records; observation never
  adopts or binds a generation. A person's Stop may interrupt a verified original
  process before adoption. Once adoption has declined a live process, leave it
  alone and isolate the session instead. Never interrupt a replacement.
- [x] The ordinary Turn terminal transaction is the release point. A person's
  Stop can release without proof. In that case retire the old native binding and
  record its id as abandoned in `runtime_records` in the same transaction as
  settlement. Use the existing delivery queue. Reject stale native selections
  and writes, including after a restart. Tell the person old work may still run.
  Disabling the backend is an explicit stop. Refresh and credential rotation
  leave the wait intact; a backend drain owns successor scheduling.
- [x] Exercise the production facade and SQLite with a shared V2 inbox, a legacy
  poll, duplicate recovery, unavailable evidence, Stop racing observation, and
  shutdown.
- [x] Review the exact change against the project checklist before handoff.
