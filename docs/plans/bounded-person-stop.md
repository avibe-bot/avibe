# Person Stop while SQLite is busy

A live agent must receive a person's Stop while another SQLite writer is held.
Keep one durable cancellation path. Retry a zero-wait writer probe off-loop
for up to 150 ms. If still busy, try the dispatched Turn or restored owner.
Only acceptance leaves a Turn-local note. The normal P0 path later consumes
that acceptance, or terminal settlement wins with the same attribution and
pinned quota wait. Absent or negative evidence never releases a Turn early.
A failed early attempt permits a fresh exact call, not a cached refusal.
Retire the pinned wait even if the Turn has ended. Isolate optional writes
in savepoints after the checks that can defer settlement.

An accepted OpenCode abort must not fail because its poll deletion failed.
Give that delete alone 150 ms to acquire the writer, then let the existing
idle sweep retry it by owner. Check for a committed terminal Turn before
reattaching a surviving poll. Exercise both restart and a new request while
cleanup is pending.

Verify file-backed writer holds, double presses, refusal, startup and restored
owners, terminal races, continuation retirement, handoff and shutdown. The
bound is to the interrupt, not a slow backend acknowledgment or a writer
arriving after a successful probe. A crash before either control or terminal
commit may forget the Stop and rerun a stopped Vibey Turn. No separate log.
