# Person Stop while SQLite is busy

A live agent must receive a person's Stop while another SQLite writer is held.
Keep one durable cancellation path. Probe the writer off-loop for up to 150 ms;
if unavailable, try the exact dispatched Turn or restored native owner early.
Only acceptance leaves a Turn-local note. The normal P0 path later consumes
that acceptance, or terminal settlement wins with the same attribution and
pinned quota wait. Absent or negative evidence never releases a Turn early.
A failed early attempt permits a fresh exact call, not a cached refusal.

Verify file-backed writer holds, double presses, refusal, startup and restored
owners, terminal races, continuation retirement, handoff and shutdown. The
bound is to the interrupt, not a slow backend acknowledgment or a writer
arriving after a successful probe. A crash before either control or terminal
commit may forget the Stop and rerun a stopped Vibey Turn. No separate log.
