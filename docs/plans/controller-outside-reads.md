# Controller reads and recovery (A6)

## Contract

Reduce repeated verification, search maintenance, mirror hydration, and startup reads without changing persisted state, accepted inputs, or session selection. There is no schema or migration dependency. Only fixed operation names and counters may enter attribution.

## Plan and checks

- Share the verified digest within one selection. Cache aged, regular POSIX files only; stream on Windows and uncertain identities. Test cold and warm reads, cancellation, and overwrite invalidation.
- Keep 16-row backfills, drain up to 64 dirty messages, and skip deletes for fresh document IDs; trace SQL across insert/update/delete, not just returned hits. Check dedicated writers retain journal mode and full sync at the pooled WAL threshold.
- Filter invalidations without trusting timestamps or enabled counts. Test unrelated commits, paused rows, raw edits and rollback repair (HFR-277); residency alone does not protect against unnecessary reloads.
- Seek all scope/anchor candidates, including unscoped and archived backend winners. Production acceptance uses a session-scoped request or FIFO and materializes the matching snapshot; steer checks Turn ownership. Seek distinct Vibey state/session prefixes rather than checking every completed Turn for artificially cross-linked data. Pin plans and compare VM work to the original query on consumed history.
- Check attribution conservation and avoid counting nested mirror loads twice. Measure mixed-load physical I/O separately after deployment.
