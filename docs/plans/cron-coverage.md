# Cron coverage and scheduled Task recovery

An in-memory scheduler cannot distinguish a missed firing from an intentional skip after restart. A one-shot already has an atomic owner: the Run that retires it. For cron, keep one inclusive UTC high-water mark per definition generation, outside the editable definition. Seed existing schedules forward only; never manufacture history. A result stamp does not re-arm a schedule. A schedule edit or resume does, even with the same expression.

## Bookkeeping contract

- No new executions, grace changes, prompts or notices in this change. No idle polling. Track only scheduled cron callbacks carrying the scheduler's due instant. Preserve existing one-shot, restart, quota and writer-retry rules.
- Plan outside the writer with the scheduler's timezone-aware trigger. Check the generation and position again under the enqueue writer. A committed Run is primary evidence even if the optional cursor write failed. Never retry a possibly committed enqueue. Check scheduler evidence from earlier binaries before inferring a gap; old creation time is only a proxy.
- The same-generation unstarted Agent Run covers a refused live tick. Only earlier uncovered firings count as misses. A replaced generation cannot take those facts; leave coverage unchanged. A command skipped behind its own failure report must not cause another report.
- Verify rollback, predecessor writes, edits and re-arm, DST, concurrent blockers, writer errors and query plans. The migration adds an empty table; a same-epoch binary rollback leaves it in place.

## Follow-up

Use the same decision for wall-clock reconciliation on startup and wake. Cache next due times; read only after invalidation or when due. Pace recovery, not live callbacks. Recover Agent work once with timing facts. Never replay a missed command; use its existing failure policy. Check the resulting inputs and restart behavior in an isolated regression environment before enabling recovery.
