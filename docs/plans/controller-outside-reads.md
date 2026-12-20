# Controller reads and recovery (A6)

## Contract

Reduce repeated verification, search maintenance, mirror hydration, and startup reads without changing persisted state, accepted inputs, or session selection. There is no schema or migration dependency. Only fixed operation names and counters may enter attribution.

## Plan and checks

- Reuse stable regular-file hashes; count binary reads across both manifest checks, cancellation, and replacement. Existing tamper tests only check the result.
- Batch more FTS work and skip deletes for fresh document IDs; trace SQL across insert/update/delete, not just returned hits. Check dedicated writers retain journal mode and full sync at the pooled WAL threshold.
- Filter invalidations without trusting timestamps or enabled counts. Test unrelated commits, paused rows, raw edits and rollback repair (HFR-277); residency alone does not protect against unnecessary reloads.
- Seek all scope/anchor candidates, including unscoped and archived backend winners. Narrow recovery by Vibey ownership without assuming snapshot and Turn sessions must match. Pin actual query plans as well as results; existing selection and partial-index tests alone allow broad reads.
- Check attribution conservation and avoid counting nested mirror loads twice. Measure mixed-load physical I/O separately after deployment.
