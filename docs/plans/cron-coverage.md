# Cron coverage and scheduled Task recovery

An in-memory scheduler cannot distinguish a missed firing from an intentional skip after restart. A one-shot already has an atomic owner: the Run that retires it. For cron, keep one inclusive UTC high-water mark per definition generation outside the editable definition. Seed existing schedules forward only; do not manufacture history. Result stamps do not re-arm a schedule. An edit or actual resume does, even with the same expression.

## Bookkeeping contract

- Record what ran. Do not enumerate due times or infer gaps. No new executions, polling, grace changes, prompts or notices. Preserve existing one-shot, restart, quota and writer-retry rules.
- Seed only missing or mismatched clocks at startup. Under the enqueue writer, advance a matching clock by key and stamp the Run with the generation, covered instant and live due. A stale callback before the reset cannot move the new clock. Never retry a possibly committed enqueue.
- A same-generation unstarted scheduler Run can cover a refused live tick. A command skipped behind its own escalation keeps separate evidence. An incompatible blocker covers nothing.
- Create, edit and resume require a fresh clock. Cleanup and live advancement use savepoints. A local failure must not undo teardown or lose an ordinary Run; a whole rollback must propagate. A live Run can retain the due without claiming a generation.
- Verify rollback, predecessor writes, edits, re-arm, reordered callbacks, both blocker paths, failure isolation and query plans. Migration creates one empty table; a same-epoch binary rollback leaves it in place.

## Activation

The first controller startup with recovery latches its UTC instant once in `state_meta` (`task_recovery.started_at`). A pre-existing record-only clock can be days old. Both discovery and the live claim count start strictly after the later of this floor and the per-definition position. Dates at or before it follow missed retirement even inside grace. A busy writer retries with the original startup instant even if only the per-definition rows are missing. An unread marker defers discovery and registration of elapsed dates until a confirmed read, not future firings; a crash before persistence can defer activation to a later start. Only a marker ahead of UTC is corrected, never advanced. Returning from an older writer reconciles unversioned scheduler Runs by their enqueue minute; manual Runs and consumed dates are not cron evidence.

`storage/task_recovery.py` separates live admission from counting. Under the writer, a scheduled cron Run owns one deterministic id for the definition and UTC instant. A primary-key check, not the optional clock, fences repeats. Snapshot the old position, expression, zone, due and admission time. An unstarted owner covers successors without changing its count. A position over five minutes in the future starts a new generation without manufacturing debt.

A short wall poll takes only uncovered work whose newest instant is over 30 seconds old. Check committed scheduler evidence with bounded keyset pages and an exact cursor comparison. An older binary can prove only the enqueue minute. Pace a poll-only Agent group when its oldest instant is over five minutes old: two admissions per five-second pass, two unfinished, one per Session. Exclude quota waits and release slots after ten minutes. Enabled Agent dates written no later than their due can be caught up; later writes retain the existing misfire behavior.

Count in worker slices at claim, using the original admission time. A real live tick can absorb earlier losses. An expired command interval produces one never-started failure under the existing incident policy, before admission if no recent tick can run, otherwise at claim with an id derived from the Run. Resolver faults or more than one million instants must not prevent ordinary execution. Verify the received line, restart and freeze in an isolated regression environment. A separate frozen-monotonic test covers suspend.
