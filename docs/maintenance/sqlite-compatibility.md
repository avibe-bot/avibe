# SQLite compatibility epoch

Implementation of section A in [the downtime plan](../plans/sqlite-upgrade-downtime.md).
The bridge, mechanical migration classification, and gated no-copy path share the
same preflight. No-copy is enabled only in a build whose immediately previous
published binary passes the real protocol/reader/writer contract. Builds with an
unverified or pre-protocol predecessor keep conservative upgrade snapshots.

## Change contract

**2026-12-14 (supersedes the December 10 pre-restart CLI rule).** Even additive
indexes can monopolize SQLite's writer. While a service holds the home, a new
launcher must use its API or return `service_update_pending` before upgrading
an existing registry. Offline openers still migrate. Test the query path against
a held predecessor, then both index builds under the new service's preparation:
`/status` reports `starting`, `database_migrating`, `step` and `elapsed_seconds`;
`/ready` carries the same progress in `X-Avibe-Migration-Step` and
`X-Avibe-Migration-Elapsed-Seconds` headers to preserve Desktop's exact 503 JSON
and migration budget. Public `/health` adds only `phase: database_migrating`
during preparation; it never carries progress or identity. Reverting the launcher
before preparation needs no schema
rollback; interruption during CREATE INDEX leaves the last committed revision
(0113 during 0114, 0114 during 0115), readable by the same-epoch predecessor.

- Revision `20261108_0076` establishes integer `state_meta.compatibility_epoch = 1`.
  Its schema is otherwise unchanged. Entering the bridge from a non-empty
  pre-protocol database always gets a fresh snapshot (clone verification is
  deferred until restore; online-backup copies are verified immediately); a marker created
  by this upgrade cannot opt that same upgrade out. Fresh databases need no snapshot.
- `storage.migrations.preflight_database` is the common decision owner.
  `MigrationPreflight.compatible_open` means the installed binary may use the
  newer schema as-is, not run Alembic against it. A full unknown exact revision
  with a supported epoch must have all required tables/columns and hard
  `INDEXED BY` indexes. New required columns must not invalidate older omitted-
  column writes. Partial/symbolic/mixed stamps, unsupported/malformed epochs,
  inconsistent required schema, unrelated branches and ancestor targets refuse
  before backup, repair or import.
- `run_migrations` returns that decision. Bootstrap/import returns immediately
  on compatible-open, without touching lifecycle receipts, replaying data
  migrations, repairing indexes or adopting a prior backup attempt. Explicit
  stores and engine factories use the same preflight; the factory caches a
  successful admission per process/path/inode, except pending copy-backed
  upgrades whose capacity must be checked again. A read-only open cannot seed
  writable upgrade admission. File replacement is rechecked. Breaking upgrades
  require **all** controller/Web/CLI writers stopped; this is not a lease.
- `MigrationPreflight.skip_snapshot` omits the copy, **not** the migration. The
  exact pending revision pair remains present and every migration still runs.
  It requires the four release conditions below and already-complete importer
  receipts; missing receipts mean unclassified repair/import work and keep the
  conservative path. A no-copy bootstrap returns without backup validation,
  receipt adoption, import replay, report-only row scans or an added full-file
  integrity scan. Existing transaction and final-schema checks remain.
- A known forward upgrade may lack the new binary's columns until its migrations
  run. An epoch marker on a known graph must match the epoch declared by that
  revision's ancestry. A supported unknown revision is the only intentional
  relaxation of the exact-revision rule in the original preflight plan.
- Every bridge-and-later revision starts a real SQLite transaction before DDL.
  DDL/data, Alembic stamp and epoch commit together. Each revision validates the
  epoch against its literal **source** declaration before its own commit, even
  at an intermediate head; a mutable Python module attribute is not authority.
  The final head's required schema is validated before commit, without a full-file scan. Transaction
  escape, ATTACH/DETACH and setting pragmas from new migration bodies are denied;
  a migration that needs them must be redesigned. Historical migration behavior
  is unchanged. Old schema-repair helpers never run on an epoch-marked database.
- Within a supported epoch, select the older binary; do **not** Alembic-downgrade
  or restamp. Crossing epochs or returning to a pre-bridge binary requires an
  explicit verified restore with all writers stopped. **Restore discards writes
  since the snapshot.** Prefer forward repair. Already-released binaries cannot
  be retrofitted: users must not invoke their raw SQLite APIs to bypass startup.

## Vault provision request cleanup

Provision requests have a seven-day deadline and expire when their Session is archived. At upgrade, the importer silently expires pending provision requests with no deadline or an already-archived owner. Expiry and the `migrations.vault_provision_expiry.v1` receipt commit together. A missing receipt disqualifies the read-only readiness shortcut and no-copy path. No schema or epoch changes: older binaries can read the existing `expired` / `skipped` states and still write their original row shape. Downgrade does not reopen retired requests.

## Pre-mutation capacity admission

A pending copy-backed upgrade first uses read-only SQLite admission, before
opening the source read/write, checkpointing WAL, creating a backup directory,
or pruning. Import/bootstrap and explicit engine factories share that boundary.
Standalone migration backups also check their actual destination before mkdir or
clone. Current-schema, compatible-open and proven no-copy paths do not acquire an
upgrade-sized normal-use free-space requirement. For a same-epoch, proven
additive upgrade of the selected home, an absent deferred-resource receipt
can also mean there is no importer work: the other receipts must be valid,
the config must read as unpaired without recovery, and the existing deferred
record predicate must find nothing to bind or seal. The probe uses the shipped
definition-type, Run-status and Delivery-state indexes. Missing indexes,
unreadable data, or a probe beyond its candidate/JSON budget keep the copy
requirement. It writes no receipt, so the first pairing can still migrate
legacy records. Current-schema readiness and the epoch-3 boundary are unchanged.

`storage/migration_space.py` reports a **conservative reserve**, not a measured
minimum or a reservation. It never assumes sparse-file savings, reusable backups,
pruning or purgeable space, and outside the exact epoch-3 conversion below it
never assumes a successful clone. For the exact clean
`0088 → 0089` transition, with page size `P`, main+WAL+journal logical bytes `B`,
and `N` rows matching the migration's guarded Skill-reference predicate:

- fresh backup allowance: `B`;
- index allowance `I = 3 × (N + 16) × P`, including fixed roots;
- additional DB workspace: existing WAL/journal bytes plus `I` and
  `32 + ceil(I/P) × (P+24)` for index WAL frames;
- SQLite temporary workspace: `2 × I` if `N > 0`, otherwise zero;
- margin: the larger of 256 MiB and 10% of all roles combined.

Counting `N` uses the existing Skill trace index; it is a migration-only scan,
not a per-request query or history rewrite. Other upgrade paths use a looser
policy of two backup-sized DB workspaces and two backup-sized temporary
workspaces. Destination paths are resolved without creating directories. Temp
placement follows the stock SQLite VFS (including its override/environment
order), not Python's tempfile choice. To avoid double-spending shared APFS/Btrfs
capacity, the all-role total is compared against every involved filesystem's
available-space reading, with aliases taking the lowest reading. This may
conservatively refuse an upgrade that independent volumes could accommodate.

The error identifies the path, observed available bytes, required reserve and
rounded-up additional GB to free. Early refusal preserves DB/WAL, backup and
lifecycle bytes. Read-only SQLite can update SHM bookkeeping; lock/log activity
and a binary switch already performed by an older installer are outside this
claim. Other processes or quotas can exhaust space after admission; a later
`SQLITE_FULL` is not described as an unchanged attempt.

A crash-left rollback journal is a distinct phase: SQLite cannot read the
committed schema until it performs recovery. A writable caller recognizes
`SQLITE_READONLY_ROLLBACK`, admits a filesystem-only generic reserve under the
migration lock, then lets SQLite recover before checking the committed revision.
Python 3.10's fallback requires both the exact read-only error and hot-journal
header; other errors never authorize a read/write retry. Explicit read-only
callers never recover. The recovered attempt keeps the generic policy rather
than switching to a potentially larger coordinated policy; any later low-space
refusal explicitly says recovery already completed. Thus crash recovery itself
may require capacity even when the recovered schema is current.

### Epoch-3 conversion on a nearly full disk

Product decision S2 (November 16) applies only to the exact `0088 → 0089`
conversion; every other path keeps the reserve above.

- **Clone first.** Where the filesystem clones (APFS, Btrfs), the backup is a
  clone and is not charged against the full-copy reserve, whatever state the
  importer receipts are in. The conversion is not refused for the reserve there.
- **No clone and the copy does not fit.** The conversion proceeds without a
  backup copy for every database at this boundary. Pending import or repair
  work runs as before, and unrelated migration batches keep the reserve above.
  The conversion is additive, runs in one transaction and rewrites no history.
  Inside that transaction it records `storage.epoch3_backup_skipped`
  (`converted_at`, `database_bytes`). That record is permanent backup
  provenance and is never deleted, so a restart between the conversion and later
  repair work cannot adopt an older failed-attempt backup. Once the service is
  up, it posts one notice to the workspace notifications; the service log
  carries the same English text from the conversion. Its wording is Product's.
  Going back to 3.2.6 still works; 3.2.5 and older cannot open the database. Once the notice exists, the
  record gains `notified_at`. Notices are posted only while `notified_at` is
  absent, and a stable message id prevents a duplicate after a crash between
  posting and acknowledging.
- **The conversion transaction itself runs out of disk.** SQLite rolls it back
  and the service stops with `DatabaseDiskFullError`. Only after a post-error
  check that the old revision, epoch stamp, schema and 0089 marker are unchanged
  does it carry `rollback_confirmed=True`, and only then do the user-facing
  surfaces say "Nothing was changed". The check does not cover DB/WAL bytes:
  clone preparation may have checkpointed committed WAL. Other failures stay
  distinct.

The service records the disk-full outcome in `runtime/service-start-failure.json`
before exiting. A start that gets past migration clears that record. `vibe status`
reports it as `state: error` with a `code`. Whoever started the service (`vibe
start`, the restart job, the Desktop startup receipt) reports the same sentence
instead of "the process exited". If the disk is so full that even this small
record cannot be written, the reason is lost and all of these fall back to the
generic "process exited" message.

**Desktop and a long update.** While the service reports that it is updating
the database, the `vibe start` that Desktop launched pauses its own startup
budget, within the existing 30-minute bound, so an update inside that bound is
not rolled back for taking long. **Known limitation:** the Desktop startup screen still waits a
fixed 120 seconds. On a disk that cannot clone, copying a large database can
take longer than that. The screen then shows its "not ready" page while the
update continues. Try again waits on the same update for another 120 seconds,
without starting a second one. Once the update has finished, Try again connects,
or shows the recorded reason if the update failed. While the update runs,
`vibe status` says so.

See [the measurement procedure](epoch3-measurements.md) for the populated
published-binary upgrade, refusal and per-writer growth acceptance.

## API for later representation changes

`storage.compatibility` owns the key, strict parser, supported-reader epoch set,
bridge revision and migration-only `advance_compatibility_epoch(connection, N)`.
A semantic change without DDL still needs a new breaking Alembic revision with
literal `MIGRATION_COMPATIBILITY = "breaking"` and `COMPATIBILITY_EPOCH = N`;
advance the marker inside that revision's transaction. The runtime's supported
reader set is separate from parsing a known old epoch for forward upgrade.

C-alt's projection-aware reader shipped in `gh-v3.2.5rc19` with support for
`{1, 2}` while retaining compatibility traces. The 3.2.6 reader bridge extends
that admission set to `{1, 2, 3}` only for a full unknown exact future revision
whose current required schema is present. It does not declare the current graph
as epoch 3, advance the persisted marker, or authorize any writer suppression.
The coordinated 3.2.7 boundary is breaking revision `20261114_0089`: it advances
marker and stamp together, adds indexed Skill reference cleanup and Session
cache cleanup triggers, and initializes the durable Vault snapshot ID allocator.
It activates cache, Vault snapshot and Skill catalog reference writes together
only when the candidate build also has an epoch-3 published-predecessor proof.
There is no historical row rewrite, reference backfill, Vault GC or VACUUM.
Building the Skill reference index is a one-time scan during the migration;
subsequent cleanup uses indexed digest lookups, including old 3.2.6 deletes.
The normal breaking upgrade snapshot remains mandatory on populated state.
See [the coordinated writer plan](../plans/epoch3-writer-activation.md).
Breaking revision `20261108_0083` activates epoch 2; it always takes the
conservative upgrade snapshot on populated state, even in an activated build. The epoch/stamp commit together, without
backfilling or deleting any history. Only exact supported committed Vibey calls
may then omit their redundant trace, and only with an epoch-2 predecessor proof.
Unmarked/unknown/non-Vibey and routed-scope fallback paths retain single-copy
traces. See [the representation contract](../plans/vibey-tool-activity-projection.md#stage-2-epoch-gated-write-suppression).

**The projection-aware rollback floor is RC19.** Select RC19 or a newer supported
reader without restamping/downgrading. Trace-only older binaries refuse epoch-2
state rather than silently dropping tool activity. An explicit verified restore
for an unsupported older binary still discards all writes since the snapshot;
stop all writers first. No automatic backfill/export or filesystem reclamation
is part of this transition. Epoch 1 alone never authorizes suppression.

## Release boundary (owner decision, 2026-11-08)

**Bridge release (R0)** means the first release of any kind, RC or stable, whose
binaries implement protocol v1. A prerelease establishes the bridge for each
DB it opens; the per-DB integer marker is the authority, not a version number.
`gh-v3.2.5rc19`, published on 2026-11-08, establishes that bridge; later stable
releases carry the same protocol. This implementation cuts no release or version.

**First no-copy release (R1)** means a later release containing no-copy activation.
The owner clarified the gate on 2026-11-08: all four conditions must hold:

1. A valid marker was already present **at the start** of this upgrade. A marker
   first written during this attempt never counts.
2. The immediately previous published binary has passed the protocol and real
   reader/writer contract test. RCs count as published binaries.
3. The exact Alembic forward path is known.
4. Every pending migration is mechanically proven additive.

This is released-predecessor capability evidence, not a claim about which binary
last wrote this particular database. There is no generation field, per-database
lineage record, or semver threshold. Missing evidence keeps snapshots enabled.
Rolling back to a pre-protocol binary requires the bridge-time backup with all
writers stopped; restoring it discards later writes. **Once that backup expires,
rollback to a pre-bridge binary is unsupported.**

### The released predecessor and the release build stamp

The `sqlite-predecessor-contract` action runs before release packaging, not on
start or update. It seeds a paired home with compact history using the
checksum-verified public `v3.2.11` wheel. The released seed is transplanted to
a fresh, bounded ext4 loop volume before the baseline; home, staging and
backups share that capacity. Before any verifier opens the held DB, the
installed candidate's Alembic graph identifies the path from the released
parent. If application revisions are pending beyond the device cut, the
ordinary CLI must refuse with `service_update_pending/not_executed`. The
main DB and all other protected state/config bytes must match, except that
SQLite's shared-memory index and an empty or valid header-only WAL may
appear or change. No rollback journal is allowed. Only the regular
`state/migration.lock` may be created or have its PID stamp changed; no
other lock file is exempt. Observed volume growth is capped by the actual
increase in allocated blocks for just those files: at most 32 KiB of SHM,
one 32-byte WAL header and one PID stamp, each rounded to the filesystem
block size (40,960 B total on 4 KiB ext4, or 36,864 B if the lock already
has its block). The proof does not remove the side files. If only the device
cut is pending, refusal is not applicable: the ordinary read must succeed;
the zero-frame WAL and SHM allowance applies but not a changed PID stamp.
It runs with bytecode writes disabled. The held stamp and rows are verified
after the opener; the capacity window is rechecked before service without
releasing or retuning the reserve. The installed candidate's service must
reach readiness in place, with history and pairing intact. Independent SQL
against the old layout supplies the expected device projection rows. The
guard checks both retained images, reports their measured sizes, and must
reject a missing device row.
The constraint establishes that the update completes with less free space
than the main DB's allocated size. It cannot rule out smaller temporary files.

For `3.2.13` and its RCs, strict qualification requires the published stable
`v3.2.12` wheel: it must read the crossed home and write to it, and the
candidate must read that write back on the same main database inode. The guard
also checks existing compact history, unknown compatible columns and JSON, and
unsupported-epoch refusal. The same-repository PR rehearsal is non-activating.
Before `v3.2.12` is published it uses stable `v3.2.11`; its unsupported-epoch
refusal is only a negative control, not a `3.2.13` fallback qualification.
After stable `v3.2.12` is public and before cutting `3.2.13`, manual dispatch of
`sqlite-predecessor-rehearsal.yml` on the exact release candidate ref with the
intended `release-tag` is required. Confirm the run's checked-out SHA matches
the intended release SHA; a PR preview (including a skipped workflow) does
not substitute for it. On a candidate with later application revisions, the
rehearsal separately tries the same installed CLI on a disposable bootstrap
copy with less than 32 KiB free and no existing SHM allocation. It logs and
uploads the observed stdout, stderr and exit code without rewriting the
product's output. This diagnostic cannot satisfy or waive the required
refusal check on the final volume.

- `VERIFIED_PREDECESSOR_EPOCH` applies only to a compatible, tested published
  predecessor and the migration snapshot policy. Skipping a snapshot still
  requires an additive same-epoch path and complete import receipts.
- **Known-by-design:** The guard does not change the compact writer policy
  shipped since rc1. With the existing literal of `3`, stored epoch 2 permits
  eligible tool projection only; epoch 3 permits compact application writes
  and eligible tool projection; epoch 4 permits neither. The #4510 lead owns
  re-keying those rules in a later product PR. The released `v3.2.11` seed
  exercises reading compact history; it does not certify a new compact writer.
- The released `v3.2.9` additive upgrade through 0106 and the exact 0088→0089
  clone-first, low-space and rollback checks are required evidence. They do not
  stamp a runtime capability or grant crossed fallback credit. The only build
  literal this guard fills is `VERIFIED_PREDECESSOR_EPOCH`.

Missing evidence blocks packaging, never startup. Source/tag fixtures and
mechanism controls cannot substitute for released wheel evidence. There is no
runtime network check, per-database lineage, or extra migration or backup step.

### Existing backup lifecycle

No-copy creates no backup attempt and changes no prior receipt or expiry clock.
A restart cannot adopt a receipt whose exact target no longer matches the live
stamp. Age maintenance may accept a **known, proven-additive, same-epoch** path
from a ready receipt's target to the live stamp, so additive upgrades do not
freeze otherwise eligible expiry. Failed, unconfirmed, restored and wrong-inode
receipts remain protected; the original 72-hour clock and exact-position count
retention are unchanged.

After the service publishes readiness, its maintenance worker also applies the
SQLite count rule on an ordinary restart, even if no new copy was taken. It
cleans up abandoned, exactly recognized copy and restore staging under the same
lock used by their writers. Recognition uses names, metadata, and small
manifests, not database contents. Deletion runs in batches; a busy lock defers
maintenance without holding up readiness. The 72-hour eligibility rules are
unchanged, but both passes leave linked state paths alone instead of resolving
through a symlink, junction or reparse point.

SQLite pruning removes only the copy, its reserved SQLite sidecars, and the
pruning receipt. It preserves unrelated files and displaced databases
(`vibe.sqlite.replaced` and `.replaced.incoming`, including their sidecars).
The retired copy is no longer a rollback point even if its folder remains.
Before unlinking any copy data, pruning renames and syncs the manifest as
`manifest.json.pruning` (or renames the database for a legacy flat repair
copy). Older builds ignore the retired name rather than discovering a partial
rollback point; later starts can finish the cleanup. On POSIX, file removal
stays within the originally opened directory even if its name is exchanged.
Windows rechecks the directory identity, but cannot pin relative deletion or
sync the directory with the Python interfaces used here. This does not change the
importer's separate JSON retention or explicit repeated restores into the same
point. Unlabelled folders are cleaned only where their original `0700` mode
can be confirmed; inconclusive Windows folders are left alone.

### Physical verification and restore

Conservative/breaking upgrades still take a fresh rollback copy. A filesystem
clone is made only after checkpointing under SQLite's exclusive writer lock;
its independent COW file preserves the source bytes, including any pre-existing
bad pages. It is **not physically verified at creation**. The existing backup
manifest records `copy_method` and `verification.status = "deferred"`. When COW
is unavailable, the SQLite online-backup path still runs `PRAGMA quick_check`
before publishing its copy and records a creation-time pass.

Neither post-migration lifecycle completion runs a full live-database scan.
Their exact revision checks, `migrated`/`validated` transitions, service readiness,
72-hour expiry clock and first/last-copy position retention remain. In these
receipts, `validated` means application-state validation completed, **not** that
the rollback copy passed a physical scan. The manifest's separate `verification`
field is the latest physical-verification result. Unverified clones may expire
under the same successful-upgrade policy; deferring verification does not extend
retention or guarantee detection of dormant corruption during startup.

`quick_check` is not proof of migration correctness. Migration writes still use
SQLite transactions, per-revision epoch checks and final schema checks. A bad
page encountered by a modern migration causes that transaction to fail and roll
back; unaccessed bad pages may remain undiscovered. The importer retains its own
`integrity_check` when it actually imports JSON/background state. No background
scan, new startup readiness gate or change to historical migration transactions
is introduced here.

Every restore through `storage.backups.restore_sqlite_backup` checks the **staged
candidate** before `_swap_live_database`, even when that copy passed a prior
check. The existing manifest is required to record the latest restore pass or
failure durably before promotion. A failed check leaves the live database and
its WAL/SHM untouched, removes staging files, and refuses that candidate. Its
error names the next older recognized directory backup, ordered by recorded
sequence (legacy timestamps only when no sequence exists), excluding known failed
copies. That is a suggestion, **not a verified or binary-compatible fallback**:
no older backup is automatically restored. Target-storage/access failures are not
proof of corruption: an incomplete attempt preserves the last completed physical
check (pass or failure), or records `incomplete` if none exists. A check that passed
before a target fsync failure retains its physical pass. Such faults neither hide
a healthy candidate nor clear a known corruption result; resolve the storage/access
problem and retry the same copy rather than losing newer writes. With no older
eligible copy, corruption/missing-source errors ask for manual recovery while
retaining the live database and backup evidence.
Stop all writers before restoring; choosing an older point discards newer writes.
The restore helper accepts only `state/vibe.sqlite` under the selected Avibe home.
To restore a different home, select it with `AVIBE_HOME` in the recovery process.
Restore refuses if that home's service or Web UI is running or cannot be ruled
out, and excludes both from starting until the swap is durable. This does not
close other SQLite clients: close those separately before restoring.
As before, a restore attempt revokes prior expiry authority even when it fails;
a successful physical check cannot revive an old readiness/expiry clock.

## Mechanical classification

Prefer additive **expand/contract** changes: add the new representation, dual-write
while old readers remain supported, and remove the old representation in a later
release with the required breaking boundary. In-place rewrites and other breaking
migrations are exceptions; explain why an additive rollout cannot meet the need.

`storage.migration_policy` interprets a small literal Python grammar and rebuilds
the corresponding Alembic operation objects without executing migration code.
The author must declare `MIGRATION_COMPATIBILITY = "additive"` or `"breaking"`;
only a proven additive body can opt in. Historical `MIGRATION_SAFETY` remains a
separate data-safety attestation, not a compatibility proof.

The canonical additive syntax uses `from alembic import op`, optional
`import sqlalchemy as sa`, literal revision metadata, and straight-line calls:

```python
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index("ix_example_name", "example", ["name"], unique=False)
    op.add_column("example", sa.Column("note", sa.Text(), nullable=True))
```

The finite allowlist is non-unique indexes on plain columns, independent new
column-only tables, and nullable or non-null literal-server-default columns.
Partial indexes are limited to frozen shapes. On `run_definitions`, 0121
streams unreleased job Watches in `(created_at, id)` order; 0123 seeks by job
ID, then `(created_at, id)`, including released and removed owners. Every JSON
extract is guarded by `CASE` and `json_valid` so old writers can still store
malformed metadata.

`20261220_0129` is an explicit additive no-op in both directions (epoch 4).
The `gh-v3.2.15rc7` build already created three optional partial indexes on
some databases. Leave those indexes in place. No opener pins them, and the
unfiltered unread and mark-read indexes remain on both paths. The release
guard pins the replacement body only against that RC; remove the inactive
declaration once the next tag ships.

### Startup cost is independent of compatibility

`migration-release-guard` checks every new `upgrade()` against the latest
release, even with a breaking declaration and a higher epoch. A partial
index on a wide table can still visit every row and follow overflow pages
to read its predicate. On a multi-GB database that can block startup for
minutes before the service can answer a request.

- `STARTUP_MIGRATION_HEAVY_TABLES` covers unbounded conversation, tool, event
  and run history with wide text, JSON or search payloads: `messages`,
  `agent_events`, `message_deliveries`, `agent_runs`, `message_revisions`, the one-per-message
  search mapping `message_search_documents`, the copy of their words
  `message_search_words`, compressed cold payloads in
  `payload_blobs`, the FTS5 table `message_search_fts` and its
  `message_search_fts_*` shadow tables.
  `messages_fts` and `messages_fts_*` are reserved under the same rule.
  Add new tables of this class here. A literal, independent, column-only
  `create_table` can create an empty table or leave one unchanged; it does
  not allow a later index build, even within the same migration.
  Never build indexes, rebuild tables or mutate history at startup. Move
  that work to resumable maintenance after readiness.
- Use literal Alembic operations. The AST decoder rejects helpers, batch
  operations, direct connection calls and opaque SQL, including `REINDEX`
  and `VACUUM`. The only SQL exception is the exact journal bundle below.
  Plain nullable or constant-default `add_column` without constraints or
  indexes is metadata-only and allowed; so are the frozen drops below.
- A nullable column on `session_envelopes` (0130) and a single index on
  `session_turns(terminal_at, session_id)` (0131) are allowed. The latter
  grows with turns but has narrow rows, not message payloads. Session and
  configuration records such as `agent_sessions` and `run_definitions`
  likewise do not accumulate a wide row per event. **Measure startup on a
  large cold copy before merge**, even outside the blocked class. An install
  must never be the first timing run.

Shallow test checkouts may know only older tags. Exact source fingerprints
identify the already-shipped operations that predate this guard. A different
revision ID or changed body does not match. Do not add new exemptions; the
full-history job independently enforces released body immutability.

### Frozen index retirements

Only literal `drop_index(..., if_exists=True)` calls on these frozen table/index
pairs are permitted, without a schema or dialect options:

- The [eleven 0126 pairs](../plans/redundant-background-indexes.md) duplicate
  all or the leading keys of surviving indexes.
- 0127 drops `messages.ix_messages_scope_unread` (`scope_id`, `read_at`),
  avoiding index maintenance on inserts and mark-read updates. Unread counts
  use `ix_messages_unread_scope` and `ix_messages_unread_session`.
  `ix_messages_scope_created` keeps both `_scope_has_history` and the
  `scopes.id` delete cascade indexed by `scope_id`.

No predecessor query pins the retired indexes. `ix_messages_session_created`
stays because the predecessor still pins it.
Existing-table uniqueness, foreign keys, checks, generated columns, other expression
indexes, rowid-alias-shadowing columns, general triggers, raw SQL, helpers,
conditionals, rebuilds, other drops, renames, unknown constructors/options and module-level
work are not proven. The trigger bundles below are exceptions, each matched word for
word together with its new independent tables. The Message-search journal writes
bounded ids only and does not invoke FTS; the optional index is built after
readiness. See [the search contract](../plans/message-search-fts5.md) and its real
old-writer, crash/resume and negative-classifier tests. The copy of the words
(`message_search_words`, `storage/message_search_words.py`) writes the text of the same Message
in the same transaction. It deletes the id first and takes any text, so it cannot
refuse a write that `messages` accepts; what was there before is copied after
readiness. `vibe data query` searches `transcript` by a word through it, and no one
reads it directly. Its tests are `tests/test_message_search_words.py`.
The definition revision counter records writes to `run_definitions` by type.
The room journal (`storage/sync_schema.py`, `tests/test_room_journal.py`)
adds only `sync_changes` and a generation/floor singleton. The former takes
nullable ids and types from old writers. A trigger replaces invalidations for
the exact same room, entity, kind and type by indexed deletion. No existing
rows are read or rewritten on upgrade. A rollback without downgrade still
journals writes but does not prune them until maintenance resumes. Downgrade
drops only these triggers and two tables; recreation resets every sync cursor.

Type sizes/precision must be literal
integers: SQLAlchemy accepting a
string constructor argument does not make its emitted DDL safe. A function or
module annotation/default that could run code is also not proof. Extend this allowlist
only with actual operation and old-writer tests, not a label exemption.

The existing release guard still checks all shipped graphs and populated
upgrades. A successor to `20261201_0107` must upgrade ordinary data even on a
home where neither sealed schedule table exists; only the device boundary repairs them.
In addition, new revisions must carry a literal classification; an
unproved additive label fails CI. Breaking revisions must declare a positive
literal `COMPATIBILITY_EPOCH` greater than both their ancestors' epochs and the
released graph's highest epoch, including semantic changes without DDL. The
whole-database boundary cannot be reused by a new breaking sibling branch.
Ancestry/dependency labels resolve through Alembic's own `RevisionMap`; augmented,
conditional or other epoch rebindings are not literal declarations. Additive
revisions do not declare an epoch boundary. Released migrations are not relabeled.
None of this gate skips a runtime snapshot by itself.

Release-cadence dependency: the immediately previous published binary must
contain the bridge and pass the real contract before a no-copy build can activate.
The actual RC19 wheel has passed at epoch 1; a local bridge fixture alone would
not prove a released rollback target. Public English and Chinese documentation
must distinguish the conservative bridge from later verified no-copy releases;
no release is created by this implementation.

## Validation

Primary owner coverage: `tests/test_sqlite_compatibility_epoch.py`. It exercises
all shared openers, real named-column writes into compatible future state,
refusal without logical/backup/receipt changes, omitted-default constraints,
known forward upgrade to new required schema, process crashes on both sides of
commit, and denial of autocommit/executescript transaction escapes. Existing
migration, readiness, backup expiry, locking and release-graph tests remain in
place. Frozen historical downgrade tests reconstruct their pre-bridge fixture
using `tests/migration_helpers.py`; that helper is not a product downgrade API.

`tests/test_sqlite_no_copy.py` owns snapshot omission, conservative fallbacks,
crash/resume, stale-attempt refusal and original-clock expiry across additive
successors. `tests/test_sqlite_predecessor_contract.py` checks predecessor
selection, fixture isolation and loss-detection in the probe; the separately
executed published-wheel probe supplies release evidence.

`tests/test_sqlite_snapshot.py` owns clone/online-copy verification and corrupt-page
restore refusal. `tests/test_state_backups.py` covers staged restore preservation,
write-order fallback hints without automatic restore, and crash/durability
boundaries. `tests/test_sqlite_backup_expiry.py` covers scan-free exact-target
lifecycle completion, fresh restore evidence (including receipt I/O failures),
and unchanged expiry/readiness semantics.

No live database, restart, release, remote operation or retention change is
part of this validation.
