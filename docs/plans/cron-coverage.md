# Cron coverage and scheduled Task recovery

An in-memory scheduler cannot distinguish a missed firing from an intentional skip after restart. A one-shot already has an atomic owner: the Run that retires it. For cron, keep one inclusive UTC high-water mark per definition generation outside the editable definition. Seed existing schedules forward only; do not manufacture history. Result stamps do not re-arm a schedule. An edit or actual resume does, even with the same expression.

## Bookkeeping contract

- Record what ran. Do not enumerate due times or infer gaps. No new executions, polling, grace changes, prompts or notices. Preserve existing one-shot, restart, quota and writer-retry rules.
- Seed only missing or mismatched clocks at startup. Under the enqueue writer, advance a matching clock by key and stamp the Run with the generation, covered instant and live due. A stale callback before the reset cannot move the new clock. Never retry a possibly committed enqueue.
- A same-generation unstarted scheduler Run can cover a refused live tick. A command skipped behind its own escalation keeps separate evidence. An incompatible blocker covers nothing.
- Create, edit and resume require a fresh clock. Cleanup and live advancement use savepoints. A local failure must not undo teardown or lose an ordinary Run; a whole rollback must propagate. A live Run can retain the due without claiming a generation.
- Verify rollback, predecessor writes, edits, re-arm, reordered callbacks, both blocker paths, failure isolation and query plans. Migration creates one empty table; a same-epoch binary rollback leaves it in place.

## Follow-up

Before inferring misses, reconcile the cursor with committed scheduler evidence, including older binaries. Bound reads and trigger enumeration, serialize per definition, and require an exact comparison for recovery. Cache next due times. Pace recovery, not live callbacks. Recover Agent work once with timing facts. Never replay a missed command; use its existing failure policy. Verify the resulting inputs and restart behavior in an isolated regression environment.
