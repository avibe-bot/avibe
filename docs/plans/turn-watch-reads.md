# Turn attribution and Watch admission during a storage stall

An indexed read can still stop the whole controller if the file stops answering. Move the reads, not the output stream or the authorization decision. No persistent format or permission rule changes.

## Dispatcher callers and ordering

- `emit_agent_message` → `_schedule_agent_run_activity`: **no new await**. Snapshot explicit lineage (which wins outright), or the context Run IDs and exact Turn token. Fold tokens into the existing single activity flush. A second output can arrive during the read; it joins the next batch, never another worker. A steer can add a Run, so read once per pending Turn per batch, never cache the answer. This is liveness only, not a message. Final or Stop can win: the activity store checks running status under the writer lock. Shutdown joins the reader and writer through the same drain.
- `_record_agent_run_terminal_result` (empty end, duplicate, suppressed Harness, IM, local receipt and Activity settlement): wait for attribution before checking the loop-owned Activity registry and writing the ledger. The writer already waits off-loop and checks durable blockers/cancellation. Keep the caller waiting through cancellation, including close-after bookkeeping. Explicit outputs do not consult the receiving Turn.
- `_output_with_turn_fallback_owner`: await election only for failure notifications, before snapshotting. Stop or replacement may supersede the runtime during election; don't publish a stale end.
- `_release_runtime_turn`: resolve resultless close-after participants before the synchronous signal/release/evidence commit. No await inside the commit, including on cancellation.
- `_record_suppressed_run_message`: join the legacy attribution and write together after local persistence, before returning or arming the commit. `_who_waits_for_the_end` already runs on a worker after pending native start.

## Runtime rights

`_run_watch` waits for a fresh decision on each cycle, before the follow-up fence, any start stamp, waiter, job or hook. Don't use an old answer for a replacement definition, or run through shutdown, denial or error. Use the runtime-work executor, not one default-pool thread per Watch. The job limit and job output paths already run on workers. The two sibling gates in `_execute_claimed_request` and `_execute_task`, including restoration of the remote caller, belong on their existing joined store steps.

## Verification

Block attribution and binding reads on events and make the loop itself release them. Existing tests hold the activity *write* or check a fast denial: neither detects a synchronous read. Check a burst, final/Stop, shutdown drain and a Watch edit or shutdown while blocked; run focused dispatcher, close-after, Watch and claimed-execution tests. Full suites run in CI.
