# Short SQLite writes

The writer excludes every other writer until commit. A wait for Python during that interval can cost more than the SQL itself. Measure the interval at the SQLite WAL writer lock in isolated tests. The service's checkout-to-finish diagnostic also includes time *waiting for* that lock.

## Watch and Task mirrors

A commit should not have to read other connections to decide whether a mirror can skip a comparison. Keep the reader's `data_version` probe. After any number of commits, a poll with a changed version checks the trigger-maintained revision for that kind in a read snapshot. A matching revision skips the resident rows. Otherwise compare the complete ordered resident rows, including when the triggers are missing. A local receipt may advance its own baseline only by its expected delta. A failed comparison asks for a reload; a failed reload leaves the mirror marked for repair.

This trades a revision check on the first poll after unrelated writes for removing probe traffic, the prepare-time Python authorizer and statement cache invalidation on the writer. Idle polls, schema, durability, event publication, commit accounting and archive cleanup keep their existing contracts.

## Isolated comparison

[Linux CPython 3.12 experiment](https://github.com/avibe-bot/avibe/actions/runs/53335478567) with a synthetic 28 GB history and one mirror. Disable each hook in turn on the same base, not a benchmark of the final patch. Count returns to Python (`PyEval_RestoreThread`) between WAL writer lock and unlock. The authorizer callbacks are already included, not additive. With 200 warm calls per operation the counts were constant:

| Operation | Both hooks | Authorizer only | Neither |
| --- | ---: | ---: | ---: |
| Watch upsert without receipt | 205 | 205 | 175 |
| Bind Session | 49 | 30 | 23 |
| Update callback | 124 | 106 | 61 |
| Merge Run metadata | 30 | 12 | 11 |
| Reserved read and update | 50 | 32 | 26 |

Quiet median hold fell from 0.428 to 0.368 ms. In a separate 41-thread saturation test, failures fell from 136 to 109 of 183 operations, including 13 pool timeouts in each. Those different success populations limit timing comparisons. In a burst of 40 letters plus a person's input, all completed with and without hooks, but the longest hold was 227 and 236 ms respectively. Removing the hooks alone does not solve contention.

## Validation and follow-up

- Trace the probe and resident queries independently: no probe SQL from commits; no resident read on a matching revision. Race an external edit with a poll and with a local receipt. Check retirement, replacement, rollback, missing triggers and both kinds of mirror.
- For remaining long holds, look first for repeated statements in one command, then for individual mutations SQLite can check and commit in one step. Keep independent callers separate. No early acknowledgement, weaker sync, retry of an uncertain outcome, or move of an authority check or event snapshot past commit.
