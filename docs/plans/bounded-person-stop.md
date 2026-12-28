# Person Stop while SQLite is busy

A live agent must receive a person's Stop while another SQLite writer is held.
Keep one durable cancellation path. Retry a zero-wait writer probe off-loop
for up to 150 ms. If still busy, try the dispatched Turn or restored owner.
Only acceptance leaves a Stop note. The normal P0 path later consumes it,
or terminal settlement wins with the same attribution. While the signal
is in progress only a canceled, stopped end may use the target. Do not
wait for the adapter: it can be the caller delivering that very end.
Only `refused` and a definitive `not_active` permit another manager signal
on the same press. Carry an unclear result into the normal unknown receipt.
A new press or recovery can try again, but after an unclear early signal
`not_active` alone cannot prove that the Turn ended. Acceptance clears that
uncertainty; independent evidence of a missing runtime still releases it.
Retire the pinned wait even if the Turn ended, including a new wait whose
latest cut belongs to that Turn. Recheck the cut under the writer lock.
After acceptance keep the exact cut fenced and retry failed retirement
with backoff up to 30 seconds, until it succeeds or the service stops.
Isolate optional writes in savepoints after all settlement guards. A local
fault skips one step; loss of the outer SQLite writer aborts settlement.
On planned shutdown keep accepted notes through pending ends. If the end
has not arrived, include the exact matching live Turn and start attempt in
ordinary shutdown settlement even without a Run. Do not retry a busy writer
or touch another direct Turn that startup should continue.

An accepted OpenCode abort must not fail because its poll deletion failed.
Give that delete alone 150 ms to acquire the writer, then let the existing
idle sweep retry it by owner. Check for a committed terminal Turn before
reattaching a surviving poll. Exercise both restart and a new request while
cleanup is pending.

Verify file-backed writer holds, double presses, refusal, startup and restored
owners, terminal races, continuation retirement, handoff and shutdown. The
bound is to dispatch on a responsive controller: another Session's write
can stall the whole controller. It does not cover a slow acknowledgment or
a writer arriving after a successful probe. A crash or a writer still busy
at shutdown can lose an acknowledged Stop before commit. Startup can then
rerun a Vibey Turn or resume a queued wait. No separate intent log.
