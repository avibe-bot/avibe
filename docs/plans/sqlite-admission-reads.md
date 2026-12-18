# SQLite admission reads (A2)

The scheduler's negative successor check can walk the entire scheduler history under the reserved writer lock. Watch admission can likewise walk a definition's history. The existing read-side plan tests don't exercise these writes, recovery membership, or roster overflow.

- Keep the atomic decisions, including aliases, worker evidence, one-shot identity and retry notices. Expose the common live statuses and exclude competing source/type keys so both admissions seek definition and status together.
- Recover membership from runtime IDs in one snapshot, retaining retired watches and strict file validation. Intersect old delegation peers with live Runs and keyed Turns before ranking; hydrate winners as before.
- Keep enrichment in the internal task mirror. A differential `ScheduledTask.from_dict` fixture found a stored `schedule_consumed` reason without a retirement timestamp survives the resident filter. Enrichment projects the owner Run's result (or nulls), while the raw row can still carry older `last_run_at`, `last_error` and `last_exit_code`. Keep public projections, invalidation, schema and indexes unchanged.
- Capture bound SQL on temporary databases, verify plans before and after statistics (including skew and legacy indexes), and check work, concurrency, fallback results and large batches under SQLite's old variable limit.
