# CoreS3 switch invalidation and downgrade options

**Draft 3.2 decision.** Keep the current database epoch. PM accepted the
v3.2.14 fixed-clock counterexample within the 24-hour retention period.
Observable switch, binding and version changes invalidate recovery. The
identical-row case can replay speech without resubmission or re-execution.
There is no independent durable off signal in the inspected legacy writers.
The trigger experiment below is historical evidence only. No migration,
trigger or release-policy change is planned.

**Evidence.** At `9ce8543af1`, `vibe/ui_server.py` stops the listener and
writes the experimental flag and desired intent. The released `v3.2.14`
(`6bb74a01acfd92d5cbd303535e2584f28c73fefd`) `storage/voice_hardware_setting.py`
upserts a boolean and a wall-clock stamp. Neither the desired intent nor SQLite's
connection-local data version proves an intervening write after a cold open.
The pairing file can stay unchanged. No `state_meta` trigger records the transition.

On a disposable migrated database, the released `run_migrations` returned
`compatible_open=True` for `20261229_0159`, epoch 4. Its own cached engine
read the flag and wrote false then true. Calling the released helper with a
fixed clock equal to the initial stamp restored the entire row byte-for-byte.
The pairing bytes stayed identical and the pending result returned. This is a
counterexample, not proof of invalidation. Released `Store.set_bot` A→B→A also restored
identical JSON, but replaced the inode. Both that operation and a released
signed `admit` invalidated the witness, including after a new admission.

**Rejected database option.** A reviewed additive migration could install
bounded `AFTER UPDATE` and `AFTER DELETE` triggers on `state_meta`, scoped to
`experimental.voice_hardware.enabled`. Leaving true or deleting the row
would delete only `experimental.voice_hardware.cores3.pending.v1` by primary
key in the same transaction. Cover insert/replace and key changes explicitly
(implicit deletes on REPLACE depend on recursive triggers). Prove rollback,
old upserts, same-clock round trips and an unrelated key. Require the exact
trigger bundle before granting restart recovery. Missing or damaged evidence
must disable recovery only. Never install triggers while reading settings.

`storage/migration_policy.py` currently admits only specific search journal
trigger bundles. A new bundle needs an explicit bounded grammar and review.
An ordinary breaking revision would advance to epoch 5. The released reader
rejected 5 with `CompatibilityEpochError` and supports 1–4. That would block
old installations. Keep epoch 4 only after proving additive compatibility
through the official migration guard and a real released reopen of the
migrated fixture. The epoch-4 probe above used the existing schema only.

**Disposable migration probe.** The released opener ran the triggers on a
fixture at 0159 and on a separately migrated fixture at `20990101_9999`.
Both returned `compatible_open=True` at epoch 4. Same-clock off/on cleared
only the pending key. A rolled-back off retained the window. Normal writes,
DELETE and REPLACE exercised the other paths. The actual test revision
committed through `run_migrations`, but `classify_migration_source` returned
`permitted=breaking` and `startup_migration_problem` rejected the bundle.
Compatible opening and release admission are separate results.

**Restore.** Both versions reject a post-cut candidate before swapping the
live path. `20261201_0107` is the epoch-4 device cut. The read-only check
rejected an actual 0159 candidate containing pending data in both versions.
The normal epoch-3 parent has no window, and creation and consumption now
require post-cut admission. No additional hook is needed for these official
restore paths. No general independent database incarnation was found. The
browser marker is conditional and absent in v3.2.14. In-memory file identity
and optional expiry receipts do not prove continuity across arbitrary offline
replacement, bypasses or unverified older tools. These remain outside the
proof. See [reproduction](cores3-idle-restart-evidence.md).
