# Keep OpenCode poll persistence off the controller loop

A competing SQLite writer delayed a 20 ms controller timer by about half a second
during a 450 ms lock. OpenCode 1.x and 2.x share these paths. The interrupted
and completed recovery tests missed starts that provably never reached native.

- Await poll writes off-loop, including progress, rebind and retirement. Do not
  send before the initial record lands. Drain started writes before cancellation
  releases ownership. Preserve the session fence and the delivery order.
- Route definitive no-write evidence through the existing pending terminal
  mechanism. Keep the exact attempt check, distinguish invalid input from
  retryable rejection, and preserve recovery records on unresolved settlement.
- Exercise a real SQLite writer against missing-start recovery, check live poll
  thread and ordering, and verify both native versions with isolated HTTP mocks.

No changes to credentials, history selection, schema or native protocol.

A tool progress update also called the session store's bulk reload after an
external write. Read active polls directly from the runtime records, by key
for one poll. Keep the full session cache and its invalidation independent.

On macOS a 450 ms competing write delayed the 20 ms timer to 481–510 ms
before the fix. Start, progress, retirement, missing-start settlement and
generation rebind measured 20–22 ms after the change. The write itself still
waits for durability. The focused OpenCode, delivery, stop and SQLite suites
passed (1,067 tests and 30 subtests).

A forced successor during missing-start settlement reproduced a stale poll delete
even when the original generation survived. Reuse the existing session admission
lock and delete before releasing it. The same interleaving now preserves the next
poll. Dual-version isolated Web checks passed for Direct, Hub, cancellation, fork,
steering, controller restart and interrupted native execution.
