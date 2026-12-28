# Keep Stop responsive during another Session's control write

A free probe is not a reservation. A second connection can take SQLite's writer
while an interrupt is out. A blocking BEGIN then delays even another Session's
Stop. Moving the recovery scan to a worker changes what it can observe: an old
pass can spend a fresh claim's only replay before its worker returns to launch it.

## Contract

- Try the actual BEGIN without waiting for the interrupt receipt (including an
  unavailable owner), pending interrupt and pending steers. Retry only a missed
  acquisition, not failed SQL, commit, publication or signal. Use the existing
  Stop writer backoff, capped at half a second, not the 30 s recovery scan.
- Recovery gains no suspension point. One owned task retries the exact work;
  pending claims recheck the Turn, control or steer batch under the writer. An
  unlink can change the version without lifting the pending Stop. Preserve the
  signal's evidence and control attempt, not a mutable adapter context. A token
  excludes concurrent recovery through the adapter call and receipt. A normal
  caller can wait for the result without owning or cancelling its persistence.
  Bound that wait by SQLite's busy timeout: an accepted person Stop still gets
  its acknowledgment and other callers the ordinary busy error. Exercise an
  unanswered call through the deadline, not just explicit caller cancellation:
  an unbounded shield would pass cancellation tests while stalling the caller.
- At shutdown give a delayed receipt one final non-waiting attempt, without
  waiting on an adapter or starting another batch. An unrecorded receipt can
  still be lost on a crash or if SQLite remains busy. A durable interrupt with
  no receipt can be retried after restart. No new log, schema, IM or copy.

## Proof

- `test_control_writer_contention.py`: an independent watchdog holds a file
  writer for up to 2 s. Check a neighboring Stop before release, then the exact
  dispatch and receipt within 1 s of release without more input. Existing tests
  held SQLite before a person's probe, not inside another control. Exercise lost
  callers, negative outcomes, a recovered reservation, writable shutdown, and an
  adapter that has not answered. A quiet recovery must finish in one loop step.
- `test_session_delivery_fsm.py`: concurrent recovery must not signal the same
  interrupt while its reply is outstanding. Hold the committed replay before
  its worker returns; check actual dispatch and original input, not just the row
  (MESSAGE-DELIVERY-017). Force all four terminal joiners before release in
  `test_terminalize_turn_offloop.py` and wake the Harness retry as soon as its
  steer materializes in `test_harness_failure_retry.py`. Earlier sleeps did not
  order these windows.
- A deferred interrupt follows the same control attempt and state across bind,
  native rebind or unlink. A starting Turn has no claim; its bind drives it.
  Force an overlapping early signal and a delayed early recorder: checking only
  a normal interrupt misses both a second signal and an abandoned wake. Also
  check `not_active` through a new manager, a Turn ending before its steer wake,
  and populated recovery loops. An empty pass never reaches the per-row awaits.
- Before merge: independent read, exact-head review and CI, busy restart S1–S4
  against both builds in the isolated release environment.

## Limits

All P0 claims remain synchronous, including a writer arriving after a free
probe, Run cancel, reset, replacement and supersession. The recovery owner,
reservation and status writes, FIFO drain, linked successor, first binding,
ambiguous launch, terminal Run follow-up and Run settlements, unsolicited status
and registration, non-durable ends, legacy restore and failed poll registration
can also block. This does not bound storage I/O, pool waits, remote authorization
or device writes, IM ingress or backend response time.

If the Agent refuses a replacement while the database is busy, the chat app’s
“queued” mark may arrive late or not at all. This applies to live messages sent
to a Bot from a chat app, repeated submissions and replacements recovered after
a restart. The message itself queues and runs. The early answer needs no restart.

If Claude hangs inside `interrupt()` holding its steering lock, a new Stop
still joins the ordinary interrupt in progress; recovery no longer queues a
second call behind that lock, and even a terminal commit leaves the token
until the call unwinds, scoped only to that Turn.
