# Online indexes for Avibe’s large SQLite ledgers

**Architecture decision proposal · 2026-12-21 · storage/backend only**

Review baseline: `a3167f9cc5` (`20261221_0136`), including #5926. Release numbers below describe compatibility scenarios, not a release commitment. The incident timings and row counts are reported inputs, not new measurements. This proposal does not install a schema or change application behavior.

## Decision in one page

**Do not schedule `CREATE INDEX` on a live heavy table, even after readiness.** Build an ordinary, narrow, indexed projection in the **same SQLite database**. Index it while empty. Serve today’s queries throughout construction. After readiness, copy history in key order in short read snapshots, apply only prepared keys in small writer transactions, check the entire projection in both directions, and publish one state row. No change to the database filename, authoritative records, or an old binary’s SQL contract.

For B3c, materialize **all open agent messages**, not a precomputed badge and not just `result`. Maintain current rows synchronously with three persistent SQLite `AFTER` triggers. Add an **ID-only, copy-time exclusion journal** for the race between reading the wide ledger and writing the shadow. Current trigger writes win. A delete or read stamp cannot be resurrected by a stale batch. Once copying finishes, the journal drains in bounded batches; steady-state reads need neither a journal merge nor a background catch-up. A 3.2.15 or 3.2.14 writer runs the same triggers without knowing the new Python code. A changing or deleting writer must be able to run without the worker; no downtime is exchanged for stale badges.

| Commitment | Design target | Important qualification |
|---|---|---|
| Availability | **0 seconds of history-dependent startup work or planned live outage**; service never waits for `ready` | Empty-object DDL only; aim for <1 ms SQL execution on the reference SSD, measure the real migration separately. Schema checks, lock admission, FULL commit and other revisions are not free. |
| Live write contention | Aim for ≤10 ms per worker write transaction, measured maximum **<20 ms** in qualification; 50 ms maximum configured busy wait | Waiting to acquire a lock is not holding it. SQLite cannot provide a hard real-time bound on a page fault, sync, scheduler pause or an unrelated transaction. Throttle or stop optional work on violations. |
| Reference build | Order of **10–30 minutes** for copy + complete verification under stated idle-to-moderate assumptions; longer or indefinitely deferred under pressure | Planning model in §8, not a benchmark. No query switch until verified. Do not confuse 17.3 GiB of database with 17.3 GiB of `messages`. |
| Rollback | Epoch 4, additive, ordinary old reads/writes; no restamp, file swap or reverse migration | **Today’s policy rejects new trigger SQL.** A narrow positive proof + actual old-writer qualification is part of this design, not an exception to skip. |
| Performance | Ship the mechanism shadow-only first; enable **per query** only if it wins | Existing indexes already seek the open subset. If the real workload does not improve, keep legacy reads and deactivate the projection. Do not pay permanent extra write costs for an unproven read win. |

**PR 0 outcome: NO-GO for `message_open_v1` (PR 1).** See the real-clone measurements at the end. Keep the pattern for future candidates; historical stamping (A7), removal of legacy indexes and splitting the canonical ledger remain separate decisions.

---

## 1. What went wrong and what SQLite can actually do

`gh-v3.2.15rc7`’s `20261220_0129` built two partial unread indexes (`author='agent' AND read_at IS NULL AND type <> 'assistant'`) and a partial mark-read index (all open agent rows). The supplied timings are **154 s on an SSD copy** (~51 s/build on average) and **212 s live** (~71 s/build on average), 1.18 million messages. The replacement body is an additive no-op in both directions. Some databases already have the three `_open` indexes **as well as** all three unfiltered indexes. A stamp alone cannot distinguish the two layouts. Leave both intact, never revive or edit 0129, and never pin the optional indexes. See `tests/test_messages_open_partial_indexes.py` and `tests/test_migration_release_guard.py`.

### One writer, not one writer per table

A native index build is a write statement, not a read-only scan followed by a short publish. SQLite’s index refill opens the source B-tree, visits records to compute the predicate and keys, sorts/builds the destination, and publishes the schema as part of the transaction. In WAL mode readers can retain their end marks, but there is **one WAL writer for the entire database**. Once acquired, that slot is not yielded between rows. `storage/alembic/env.py` even starts `BEGIN IMMEDIATE` before each modern revision; three builds in one revision can occupy **one continuous** writer interval. Moving the statement to another connection, thread or process moves CPU work, not the lock. A live writer arriving early enough in a 50 s interval waits past `storage/db.py`’s 5,000 ms timeout; even the optional three-attempt worker retry budget is about 15.15 s. Other tables, CLI, Web and the controller all contend. A lower busy timeout limits waiting **before** a lock, not how long a successful build owns it. Interrupting the statement rolls it back; there is no durable resume key. [S1, S2]

PostgreSQL’s `CONCURRENTLY` is a protocol involving a not-yet-valid index, concurrent maintenance, multiple scans/transactions and snapshot waits. Stock SQLite’s `CREATE INDEX` grammar and execution model do not expose that protocol or an API to append a prebuilt B-tree to an open database. `IF NOT EXISTS`, partial predicates, `REINDEX`, extra sort threads, savepoints and a progress handler do not change this fact. [S1, S3]

### Why a tiny partial index can cost gigabytes of reads

In `storage/models.py`, `messages` is a rowid table with a text-like `id` primary key. Identifiers, platform, author and type precede `content_text`, `content_json`, `metadata_json`; `created_at`, `updated_at`, `delivered_at`, `read_at` follow them in the model. Check the **physical** column order on each historical lineage using `table_xinfo`; old `ADD COLUMN` sequences need not match model order. SQLite stores a record header (including serial types/lengths) and column data in order. With usable page size U, a table leaf stores the full payload locally up to U−35 bytes (4,061 at U=4,096). A larger record keeps a computed local prefix; the remainder uses a linked chain with U−4 payload bytes per overflow page. [S4]

A required value near the end can require walking that chain. Skipping JSON decoding does not guarantee skipping the intervening I/O. Conversely, not every column access reads every overflow page: NULL tests can sometimes use the serial type alone, predicates can short-circuit, and page/overflow caches and pointer maps matter. The expression `coalesce(delivered_at,created_at)` needs actual values for matching rows. A small output reduces index size and some sorting, **not** the number of rows whose eligibility must be determined during native build. Even one extra 4 KiB page per source row averages ~4.5 GiB of page traffic per pass. Repeating three builds can repeat much of that work. Inspect actual VDBE opcodes, page layout and I/O on the clone rather than inferring bytes from elapsed time. [S2, S4]

## 2. Options and decision matrix

Scores: **5 best, 1 worst**; complexity is scored for *simplicity*. Lock score means availability to another live writer, not whether the long operation happens on a specially named thread. These are engineering judgments, not measured results. A blackout or unsafe rollback disqualifies a default online path regardless of the sum.

| Approach | Startup | Live writer | 3.2.14/15 rollback | OS parity | SSD writes | Plan control | Simplicity | Sum /35 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Native DDL in a background thread (control) | 5 | 1 | 5 | 5 | 4 | 4 | 5 | 29 |
| **A. Same-file resumable companion** | **5** | **5** | **5*** | **5** | 3 | 5 | 3 | **31** |
| B. Clone, build, replay, swap | 5 | 1 | 2 | 1 | 1 | 4 | 1 | 15 |
| C. Narrow canonical ledger, then native build | 4 | 2 | 1† | 5 | 2 | 4 | 1 | 19 |
| D. Explicit offline maintenance | 5 | 1 | 5 | 5 | 4 | 4 | 4 | 28 |

\* Conditional on the persistent writer contract, gates and tests below. † Removing inline canonical values now would break older readers. Reader-first expansion alone is compatible but does not shrink history.

- **A — default for a proved hot query.** Small empty schema addition, then resumable reads and 5–10 ms target writes; constant-sized publish. Queries explicitly choose the compact relation. Price: extra storage, trigger execution on old and new writers, extra WAL and an application-level SQL branch. This accelerates defined query families, not arbitrary SQL or a new uniqueness constraint. Do not introduce a companion when a rewrite of an existing query or an existing covering index already meets the goal.
- **B — reject for a live home.** `storage/backups.py::_try_clone_sqlite_snapshot` already illustrates why a main-file clone needs a stable checkpoint and exclusion: an APFS `clonefile` or supported Linux `FICLONE` can cheaply share initial extents, but readers may block this path, writes unshare pages, and ordinary Linux filesystems and Windows cannot assume it. SQLite online backup is a consistent alternative, with full-copy space/time and potential restarts. A 17.3 GiB copy needs about another 17.3 GiB before indexes, WAL, delta log, rollback/staging and sort workspace if not cloned. **Never apply the live WAL to the indexed clone:** WAL frames are physical page images; root allocations, schema cookies, freelists, page numbers and WAL generations diverge. Logical replay would need gap-free capture from the snapshot boundary of **every** table, transactions in commit order, metadata, deletes, IDs, cascades and trigger side effects exactly once, across every writer. Replaying only messages loses unrelated writes. If replay cannot outpace ingress, it never catches up. [S1, S5]
- Even with correct replay, B needs a global admission barrier, final commit watermark, catch-up, validation, closure of all pools, CLI/other processes and readers, checkpoint/sidecar isolation, durable staged swap manifest, file and directory durability, reopen and binding revalidation. POSIX rename does not move open descriptors to the new inode; reusing the pathname can mix WAL/SHM files. Windows handles may deny replacement. A rename is not an atomic switch of main/WAL/SHM. Recovery needs an unambiguous winner on every crash edge, and cannot restore the old image after accepting new writes without losing those writes. The pause includes draining clients + tail replay + sync + reopen, plausibly seconds to minutes, no finite bound. `RegistryBinding`, same-inode predecessor proof and the stopped-writer restore path are contrary to a hot swap. Reserve this technology for verified offline restore, not routine indexing. [S5]
- **C — long-term complement, not a substitute.** Move wide payloads out of hot rows using a reader-first plan (§10). A 10–30× speedup is an experimental hypothesis about eliminating overflow traffic, not a guarantee. Even if achieved, 50 s becomes ~1.7–5 s, not <20 ms. Sort and index insertion still cost time. Keep the heavy-table rule and A for large online deployments.
- **D — escape hatch.** Explicit, cancellable, owner-initiated, all clients stopped, enough disk, verified backup/recovery, check schema and free space, single native operation per transaction, validate and reopen. Use `CREATE INDEX` for missing optional indexes, `REINDEX` only to rebuild existing ones. Report progress and the last committed operation; an interrupted statement starts over. Expect minutes for the original three builds plus checks. Suitable for a known maintenance window, an infrequent one-off index or repair, never auto-run on upgrade or first query. A missed window must not affect correctness.

## 3. Correctness contract and writer choice

Define, in a committed database snapshot S:

```text
open(m) = (m.author = 'agent' AND m.read_at IS NULL)
P(m)    = (m.id, m.platform, m.type, m.scope_id, m.session_id,
           coalesce(m.delivered_at,m.created_at))
Ready(v1,S) => message_open_v1(S) = { P(m) | m in messages(S), open(m) }
```

Equality is by primary key **and every projected value**, with null-safe comparison. It includes old unstamped `assistant` rows, non-badge types, unknown platforms, null scope/session IDs, reassigned messages and orphans. It says nothing about user authorization. `messages` remains the sole authority. No cutover on partial coverage, a row-count match, a remembered process flag, or the absence of recent writes.

### Three choices

| Mechanism | Old binary while new worker is absent | Ongoing charge | Verdict |
|---|---|---|---|
| Application dual-write + application generation | Old code changes neither projection nor generation. A new process can see `ready=1` and a perfectly matching **stale** counter. | Cheap on unmodified old writers; difficult to enumerate every path/process | Reject as sole proof. A DB-triggered invalidation generation could force fallback after any write, but is itself a trigger and still needs reconciliation. |
| Persistent trigger-written dirty IDs only (0086 model) | IDs accumulate durably. No dependence on new Python. | Usually one keyed write per changed ID; permanently asynchronous | Good for FTS or costly projections. For exact badges use `(shadow minus dirty) UNION ALL current open ledger rows for dirty IDs` in one snapshot, or use legacy for the entire query while any dirty ID exists. A naive union double-counts moved/closed records. Bound overlay size and fall back above the cap. |
| **Direct AFTER maintenance + copy-time old-key journal** | Each successful ledger write updates the narrow relation in the same transaction, including after rollback. | State probe and keyed DML only on relevant transitions; no steady-state queue | **Choose for B3c** if the insert/update/delete and read gates pass. No window in which a newly delivered reply is missing. |

`PRAGMA data_version` can notice another connection’s commits during one connection’s lifetime; it is not comparable across process restarts, is not per table and does not change for that connection’s own commits. Neither max ID/time, row count, `updated_at`, run version, WAL size nor a startup receipt detects every update/delete or a concurrent predecessor. [S6]

For the journal-only variant, if payload reads are outside the writer lock, never acknowledge an ID solely because it is still in the queue: it could have been changed again. Use a fresh, non-reusable event token per dirtying write and conditional apply + acknowledgement under the same writer transaction, or use an unbroken SQLite read snapshot promoted to a writer and retry the entire read on `BUSY_SNAPSHOT`. An `INSERT OR IGNORE` set and unconditional delete works in the current FTS refresh because the critical read and acknowledgement are **inside** its writer transaction. Do not transplant that acknowledgement into split-phase I/O.

### Step-back and mixed writers

1. Candidate (“3.2.16”) commits the additive revision, then activates maintenance, copies, verifies and publishes. Epoch stays 4. Selection of the old executable **does not run** `alembic downgrade`, remove tables or reset the stamp.
2. In the inspected `v3.2.14` and `gh-v3.2.15rc8` sources `SHIPS_V1=True` and `supported_reader_epochs()` includes 4. For an exact unknown future revision, preflight checks required tables, columns, omitted-column writes and hard `INDEXED BY` dependencies; compatible-open does not migrate/repair/import the future schema. `ix_messages_turn_id` is a hard dependency; the three unread/mark indexes are not in that list. Keep them anyway for performance. This source inspection is **not** installed-wheel proof, nor a claim about a future 3.2.15 stable wheel.
3. Old inserts, updates and deletes run **the persistent database triggers** automatically on the writer’s SQLite connection. They are not TEMP triggers or Python callbacks. Open insert → add; read stamp/delete → remove; promotion, unstamp, type, ID, timestamp, scope or session change → replace the projection as applicable. A rollback of the source transaction also undoes these operations. A binary that steps back mid-copy still maintains the shadow and fences stale copy work; a step-back before activation leaves no readable shadow. Serialized old/new writers have the same semantics. [S7]
4. On re-upgrade, validate the schema contract and durable state on the selected file. A valid ready projection needs no catch-up. Otherwise use the legacy route and resume or reset. Unsupported epochs, malformed stamps and incompatible required schema retain existing refusal behavior. Never treat a version number as evidence of the last writer. Mixed DML support is not permission for two services to migrate a held home.

## 4. Exact v1 schema and proof surface

One new revision after the actual head at implementation time, following `20261112_0086_message_search_journal.py` in structure. Use literal `MIGRATION_SAFETY = "additive"`, `MIGRATION_COMPATIBILITY = "additive"`, **no** `COMPATIBILITY_EPOCH`, no data initialization. The following gives the exact SQLite shape. Emit tables via straight-line `op.create_table` with `sa.Text()`/`sa.Integer()`, `nullable` and `primary_key` as shown, literal string server defaults; indexes via literal `op.create_index(..., unique=False, if_not_exists=True)`. **Not** a multiline `op.execute` for tables or indexes. Mirror the tables/indexes in `storage/models.py` and the relevant post-cut head admission inventories in `storage/migrations.py` without retroactively requiring them on pre-cut parents.

```sql
CREATE TABLE IF NOT EXISTS message_open_state_v1 (
  id INTEGER PRIMARY KEY NOT NULL,
  format INTEGER NOT NULL,
  build_id TEXT NOT NULL,
  phase TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 0,
  ready INTEGER NOT NULL DEFAULT 0,
  schema_cookie INTEGER NOT NULL,
  high_id TEXT,
  cursor_id TEXT,
  verify_high TEXT,
  verify_cursor TEXT,
  scanned INTEGER NOT NULL DEFAULT 0,
  copied INTEGER NOT NULL DEFAULT 0,
  verified INTEGER NOT NULL DEFAULT 0,
  fault TEXT
);
CREATE TABLE IF NOT EXISTS message_open_v1 (
  message_id TEXT PRIMARY KEY NOT NULL,
  platform TEXT NOT NULL,
  type TEXT NOT NULL,
  scope_id TEXT,
  session_id TEXT,
  order_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_mov1_scope ON message_open_v1
  (platform, type, scope_id, session_id);
CREATE INDEX IF NOT EXISTS ix_mov1_session ON message_open_v1
  (platform, type, session_id);
CREATE INDEX IF NOT EXISTS ix_mov1_mark ON message_open_v1
  (session_id, order_at, message_id);
CREATE TABLE IF NOT EXISTS message_open_fence_v1 (
  message_id TEXT PRIMARY KEY NOT NULL
);
```

The singleton is `id=1`; only the worker writes state, using a fresh unique `build_id` for every reset/activation generation. No foreign keys, payloads, JSON, UDFs, generated columns, triggers on derived tables, partial/expression indexes or new uniqueness on `messages`. The projected PK is the non-null source PK, `order_at` is non-null because `created_at` is. Preserve BINARY text order, exact timestamp bytes and nullable keys. No filtering based on catalog contents in the stored shape. One row and four secondary B-trees including the implicit text PK index are maintained per open message. The fence is not a replay queue and does not store message content.

### Trigger bundle

Emit each of these **three** definitions as its own literal `op.execute` (trailing outer semicolon may be omitted consistently). No SQL generators, functions imported by the migration, general SQL parser exception or runtime trigger installation.

```sql
CREATE TRIGGER IF NOT EXISTS mov1_ai AFTER INSERT ON messages
WHEN NEW.author = 'agent' AND NEW.read_at IS NULL
 AND EXISTS (SELECT 1 FROM message_open_state_v1 WHERE id=1 AND active=1)
BEGIN
  INSERT INTO message_open_v1(message_id,platform,type,scope_id,session_id,order_at)
  VALUES(NEW.id,NEW.platform,NEW.type,NEW.scope_id,NEW.session_id,
         coalesce(NEW.delivered_at,NEW.created_at));
END;

CREATE TRIGGER IF NOT EXISTS mov1_au
AFTER UPDATE OF id,author,read_at,platform,type,scope_id,session_id,delivered_at,created_at ON messages
WHEN ((OLD.author = 'agent' AND OLD.read_at IS NULL)
   OR (NEW.author = 'agent' AND NEW.read_at IS NULL))
 AND EXISTS (SELECT 1 FROM message_open_state_v1 WHERE id=1 AND active=1)
BEGIN
  INSERT INTO message_open_fence_v1(message_id)
  SELECT OLD.id FROM message_open_state_v1
   WHERE id=1 AND phase='copy' AND OLD.author='agent' AND OLD.read_at IS NULL
     AND OLD.id<=high_id AND (cursor_id IS NULL OR OLD.id>cursor_id)
     AND NOT EXISTS (SELECT 1 FROM message_open_fence_v1 WHERE message_id=OLD.id);
  DELETE FROM message_open_v1 WHERE message_id=OLD.id;
  INSERT INTO message_open_v1(message_id,platform,type,scope_id,session_id,order_at)
  SELECT NEW.id,NEW.platform,NEW.type,NEW.scope_id,NEW.session_id,
         coalesce(NEW.delivered_at,NEW.created_at)
   WHERE NEW.author='agent' AND NEW.read_at IS NULL;
END;

CREATE TRIGGER IF NOT EXISTS mov1_ad AFTER DELETE ON messages
WHEN OLD.author = 'agent' AND OLD.read_at IS NULL
 AND EXISTS (SELECT 1 FROM message_open_state_v1 WHERE id=1 AND active=1)
BEGIN
  INSERT INTO message_open_fence_v1(message_id)
  SELECT OLD.id FROM message_open_state_v1
   WHERE id=1 AND phase='copy' AND OLD.id<=high_id
     AND (cursor_id IS NULL OR OLD.id>cursor_id)
     AND NOT EXISTS (SELECT 1 FROM message_open_fence_v1 WHERE message_id=OLD.id);
  DELETE FROM message_open_v1 WHERE message_id=OLD.id;
END;
```

**Why this is compatible, and where the claim ends:**

- `UPDATE OF` fires when a column is in `SET`, not only on value change. `WHEN NEW...` alone on UPDATE is wrong: it misses rows leaving the open set. Restrict to source dependencies, inspect both images, and test every listed name against the real schema: SQLite silently ignores unknown `UPDATE OF` names. `metadata_json`, `content_json`, `content_text`, `updated_at` and `context_seq` alone do not affect this projection. Ordinary notice metadata remains a ledger predicate (§7). No trigger reads `messages` again. [S7]
- A non-open insert evaluates a trigger condition but adds no projection row. An open insert costs a state lookup and an insert into the table, PK and three indexes. A close/delete costs keyed removal; an open→open change can cost delete + insert. During copy a qualifying OLD key can also take a fence probe + one distinct write. Trigger code generation/OLD column loading can still fetch late columns on updates/deletes even if `WHEN` is false. Large cascade/mark operations pay per source row. Measure inactive as well as active overhead; it is not zero. Do not derive foreground lock bounds from the worker batch size.
- Plain supported source statements cannot introduce a duplicate projected ID: the ledger PK admits at most one row; UPDATE removes OLD first; copy never overwrites an existing row. Explicit `NOT EXISTS` guards fence deduplication rather than depending on an inner `OR IGNORE` surviving an outer conflict policy. No trigger calls `RAISE`, parses JSON, recurses, relies on FTS trigger order or changes source values. Direct `changes()`/driver rowcount excludes auxiliary trigger changes; audit uses of `total_changes`. Any real disk/full/I/O failure in a trigger can still fail the foreground statement. Never acknowledge a write that failed. [S7, S8]
- Basic trigger syntax, `EXISTS`, `INSERT ... SELECT` and `coalesce` work on the 3.35-era grammar; no `RETURNING`, DML CTE, extension, optional tokenizer, app function or custom collation. Check the actual linked libraries and trigger enablement of **all supported writers**. Ordinary top-level triggers work with `recursive_triggers` OFF or ON. Test FK cascades and coexisting 0086 triggers at both settings. `legacy_alter_table` controls rename rewriting, not DML execution; never depend on a rename or table rebuild. Keep the normal `foreign_keys` setting. [S6, S7]
- **Important counterexample:** `INSERT OR REPLACE`/`UPDATE OR REPLACE` can implicitly delete a different ID on a unique native identity or context key without firing DELETE triggers when recursion is off. Even same-ID open→closed replacement can leave a ghost. A dirty journal has the same blind spot. Do not “fix” only the new connections’ pragma. No direct replacement of `messages` appeared in the inspected writer searches; that is not sufficient certification. Require SQL-traced old/new writers, import/restore/repair paths and a CI ban on replacement for this table. Ordinary `ON CONFLICT DO UPDATE` must exercise the UPDATE path in tests. If any supported writer disables triggers, uses unsafe replacement or bypasses SQL, **block activation** until that writer is below the rollback floor or its complete effects can be captured. Arbitrary external database surgery is not a supported writer. [S7]

### CI, preflight and release integration — necessary work, not assumed green

1. `storage/migration_policy.py::_emitted_operations` calls `_validate_search_journal_operations` for **any** executed SQL. Today only the exact three 0086 trigger bodies with their specific state and dirty tables are accepted. The projection’s ordinary empty tables and indexes fit the grammar; the new triggers **do not**. Both `startup_migration_problem()` and `classify_migration_source()` must pass. A breaking label does not escape the startup proof.
2. Extend the validator to dispatch to exactly one complete, versioned, frozen bundle (0086 unchanged or this revision). Prove literal names, event columns, order of body statements, NEW/OLD membership, target/column/default/PK shapes, key order, flags, activation, no extra operations or target constraints, and exact SQL bytes or token-faithful equivalence including string literals. No whitespace folding inside quoted literals, general trigger allowlist, arbitrary raw SQL, body hash exemption or `_PRE_GUARD_BODIES` additions. Add negative mutations for each. Reserve the now potentially large projection and fence names against future startup builds/rewrites; allow only this proved empty-birth bundle, never a general heavy-table exemption. A v2 index layout is a **new** empty relation, not DDL over populated v1.
3. `IF NOT EXISTS` supports head-shaped unversioned replay; by itself it does **not** establish emptiness or correctness. Before running this exact revision, inside the existing migration transaction envelope, prove from schema metadata that objects are absent, or verify the exact precreated table/index shapes and trigger compatibility. Accept triggerless `metadata.create_all` fixtures only with inactive empty derived storage (bounded `LIMIT 1` probes); require the indexes to exist on any preexisting populated target. Reject collisions, missing indexes on populated targets and conflicting triggers **before** any index build, never “repair” them by scanning at startup. Keep this bounded envelope validation out of the literal migration body. Validate resulting definitions before commit. Current Alembic `BEGIN IMMEDIATE`, authorizer, epoch and stamp transaction remain intact. Fixture-only reversal drops triggers before their targets; product rollback never reverses DDL.
4. With metadata-owned tables, `_compatible_schema_problem` requires their columns on candidate head. Classify the actual new revision exactly once in `scripts/sqlite_predecessor_contract.py::OPENER_REQUIRES_REFUSAL`, **not** `OPENER_NEEDS_NOTHING`; see `test_optional_opener_revision_adds_no_required_model_tables`. A candidate ordinary command must not migrate a held predecessor; preserve `service_update_pending/not_executed`, byte/growth bounds, API-first path and service-owned preparation. Pre-revision read utilities that legitimately operate without these objects must keep using legacy SQL. Missing optional readiness is not missing required schema: if a trigger target table itself is gone, even old writes can fail to prepare; keep normal schema refusal/repair policy, not a false fallback guarantee.
5. Preserve no-copy policy; the literal classification alone grants no permission. General `skip_snapshot` depends on existing marker, verified published predecessor, exact additive path and import conditions. Current post-device-cut preflight also has a distinct `backup_omitted` path (`storage/migrations.py`, around lines 1015–1019 and 1071–1083); do not conflate the two or introduce a bypass. The released wheel contract selects a real published predecessor (RCs count). `_cross_and_reopen` and `_verify_future_schema` already test same-inode round trips, unknown columns/defaults, future stamp and unsupported-epoch rejection. The existing `exercise` agent `output` append and `verify` history check do **not** prove a ready shadow stays exact. Extend that proof (§9); never hand-stamp `VERIFIED_PREDECESSOR_EPOCH`.

## 5. Backfill protocol: no source scan with the writer held

### Ownership and state machine

A compiled, versioned descriptor per access path supplies the projection, stable key, DDL manifest, ordered read, conflict-safe apply, reference query, plan assertions and budgets. Shared code owns scheduling, state transitions, timeout restoration, cancellation, telemetry and bounded cleanup. No user-supplied SQL, dynamic startup DDL or general migration executor. Use one typed implementation for v1 and extract a wider abstraction only as another table needs it.

| Phase | active | ready | Allowed work / read path |
|---|---:|---:|---|
| absent, `off`, `reset`, `failed` | 0 | 0 | Legacy only. Reset clears **both** derived relations in chunks before activation. |
| `copy` | 1 | 0 | Direct DML + old-key fences in the unprocessed suffix. Legacy reads. |
| `drain` | 1 | 0 | All source ranges covered. No more fences created; remove existing ones boundedly. |
| `verify` | 1 | 0 | Direct DML only. Bidirectional range check, legacy reads. |
| `shadow` | 1 | 0 | Complete verified projection; sampled query comparison, return legacy results. |
| `ready` | 1 | 1 | Direct DML only. Approved query families may use v1; all others stay legacy. |

Only the controller’s post-readiness worker starts builds. A second worker must be harmless even if accidentally started. Use the existing bound cached engine, not a raw pathname or a second database. For every transition `BEGIN IMMEDIATE`, recheck file binding, known format, schema cookie, build ID, expected phase, active/ready flags, cursor and high key. Use conditional updates (`cursor_id IS :expected` handles NULL) and require exactly one changed state row. Roll back and reread on mismatch. No long-lived process mutex, timestamp lease or readiness cache is a correctness boundary. For reset/disable rotate `build_id` and set `ready=active=0` atomically **before** any chunked clearing. Never reactivate partially cleared storage. Unknown future format: leave it alone and use legacy. An old process must not rebuild a future projection it does not own.

Before activation verify exact table/index/trigger definitions and PK facts against `sqlite_schema`, `table_xinfo` and `index_xinfo`; check the build’s known source dependencies, epoch and file identity. Record the observed read-only `PRAGMA main.schema_version` cookie in state; do **not** set it. Open each admitted connection against the right registry; require matching cookie on the reader’s snapshot and revalidate actual DDL on fresh admission/file replacement. A cookie alone can repeat across restored files. Missing trigger, changed definition, stale cookie, malformed state, unknown generation or mismatch → no accelerated reads. After legitimate unrelated DDL (e.g. first FTS initialization or `VACUUM`) revalidate definitions and **reverify** before republishing; restart an incomplete build conservatively if continuity is unknown. If definitions are missing, wait for reviewed repair, not a blind rebuild. A deliberate drop/write/recreate or direct state edit outside supported paths is not authenticated by a cookie. Do not rely on sampling to cover a known capture gap.

### Copy algorithm

1. With empty, validated targets, activate a fresh `copy` row and capture `high_id` with `SELECT id FROM messages ORDER BY id DESC LIMIT 1` **in the same tiny writer transaction**. Verify an endpoint seek on the text PK; this is a single covering key lookup, not a wide read. NULL high means there was no backlog. All commits after this point run the triggers, including inserts behind the cursor. The cap prevents chasing a busy, growing tail. Prefer `id` (time-sortable for current append but not assumed monotonic) over hidden `rowid`, which is not a stable bookmark across `VACUUM` on this schema. [S9]
2. On a worker connection start an explicit **read** transaction (`BEGIN` with no prior DML); read state, then the following query, dropping the lower bound on the very first page. Read at most 256 **source** keys, including closed and non-agent rows. Bound also by projected bytes (e.g. 256 KiB) and elapsed time; use an interruptible progress handler on the owned connection if needed. Close the statement, end the read transaction and release the connection before waiting or applying. Do not issue `SELECT *`, `OFFSET`, a global count or `WHERE open LIMIT 128` that can walk a million closed records. SQLAlchemy logical autobegin is not a SQLite read snapshot in legacy sqlite3 mode.

```sql
SELECT id, platform, type, scope_id, session_id,
       CASE WHEN author='agent' AND read_at IS NULL
            THEN coalesce(delivered_at,created_at) END AS open_order
FROM messages
WHERE id > :cursor AND id <= :high
ORDER BY id LIMIT :source_limit;
```

`open_order IS NULL` means skip, relying on the source NOT NULL contract. Bind as exact original values, not parsed/normalized timestamps. Never mistake a cancelled/truncated read for EOF. Huge individual keys or pathological storage classes outside supported writer contracts should fail the optional build, not skip a row. Keep snapshots short even if storage is cold. The normal order is a PK range search plus row fetches. If legacy IDs scatter, measure the cost; only use a rowid-based implementation for a different table with a durable `INTEGER PRIMARY KEY` alias or an explicit invalidation proof.

3. Prepare consecutive **prefixes** of each fetched page. Start at 64 open rows/transaction, adapt toward 128 (max 256), preserving all skipped IDs in the prefix boundary. Each prefix is applied in a fresh `BEGIN IMMEDIATE` after cancellation and compare-and-set checks. No source column is read under this write lock. Use one prepared statement repeatedly or bounded parameter groups within the linked runtime’s variable limit:

```sql
INSERT INTO message_open_v1(message_id,platform,type,scope_id,session_id,order_at)
SELECT :id,:platform,:type,:scope_id,:session_id,:open_order
WHERE NOT EXISTS (SELECT 1 FROM message_open_fence_v1 WHERE message_id=:id)
  AND NOT EXISTS (SELECT 1 FROM message_open_v1 WHERE message_id=:id);
```

4. Check elapsed time and cancellation at least every 8 rows (each row for slow batches). Stop adding rows around 5–7 ms to reserve commit time. Advance `cursor_id` **only to the last fully processed source key**, even if no row qualified. Increment scanned/inserted counters and commit in that same transaction. Roll back incomplete work on cancellation/error. Continue the unused in-memory suffix only if the next durable state still matches; otherwise discard it. Do not sleep holding a transaction. An empty, successfully exhausted range with the same CAS enters `drain`. An intervening insert in that range was already handled by a trigger. Fences are ignored only after the last possible stale plan has been invalidated by the phase change.
5. Drain with `DELETE FROM message_open_fence_v1 WHERE message_id IN (SELECT message_id FROM message_open_fence_v1 ORDER BY message_id LIMIT :n)` under the same adaptive budget. No standalone unlimited delete or dependency on `SQLITE_ENABLE_UPDATE_DELETE_LIMIT`. Use the same pattern on the projection for reset. After an empty probe, take the greater of the two last keys from source and projection (handle empty sides explicitly) for `verify_high`, and enter `verify`. Never rely on `COUNT(*)` as a readiness test.

### Why splitting read and write is safe

An unfenced `INSERT OR IGNORE` is **wrong**: the worker reads open A, an older client marks A read and deletes the shadow row, and the worker reinserts stale A into an empty slot. Here, changing or deleting an unprocessed open OLD key records that key in the fence **in the same transaction**, before dropping its old image. No writer clears that fence through the copy phase. A subsequent reopen or ID reuse is inserted by the direct trigger, even while fenced. An insert or closed→open transition needs no OLD fence: it installs the new current value; if that value later disappears it then has an open OLD key. An ID move fences the old key and installs the new one. Updated open rows cannot be overwritten by the worker. Source changes after the worker acquires the lock serialize after its commit. A stale second worker cannot apply after the cursor, phase or build ID changes.

Inductively, on each committed step all keys at or below the processed cursor and all keys above the original high-water mark are correct. In the remaining suffix, unchanged original rows can be copied; all open departures are fenced, and newly open rows are already installed. At EOF the relation is exact. No transaction spanning two connections and no second read of late columns while holding the writer is required. Crashing before commit repeats the prefix; after commit both cursor and data survive or roll back together. Pruning a fence early, applying `UPSERT DO UPDATE` from a stale image, reusing a generation after reset, or advancing to the end of a partially applied page breaks this proof.

### Verification and atomic publish

For each chunk, read both ordered streams inside **one short SQLite read snapshot**, from just after `verify_cursor` through `verify_high`. Take at most 256 source keys (including negative examples) and 256 projection keys. An exhausted stream covers through the high bound; a full stream covers through its last returned key. Compare only through the **lesser** covered endpoint. Filter source to open, then compare sorted keys, all projected fields and NULLs, independently of the copy SQL. This catches extra/orphan rows even beyond the last source ID, missing rows, wrong scopes/order and a stale row for a now-closed ID. Empty/empty has an explicit completion case. Never compare successive autocommit results or two unaligned LIMIT pages. Advance the verifier cursor with the same CAS protocol, and only after an exact match. Concurrent compliant DML preserves already-checked ranges. No long-lived snapshot pins the WAL for a whole verification pass.

Mismatch → return legacy, quarantine generation (`failed`, inactive, not ready), record a sanitized reason and require a bounded reset after diagnosis. On successful coverage enter `shadow`. Sample representative old/new service calls with the **same** authorization, masks, arguments and read snapshot; compare complete maps, IDs, cursor order, no-op decisions and candidate ID sets, not just totals. Never execute two mark-read writes in production. Bound and sample comparisons off the event loop; disable the candidate on first mismatch. After release qualification and local verification, a single conditional state update flips `phase='ready', ready=1` with active capture unchanged. Readers see the old or new state with the corresponding data, never a half-swap. A read kill switch can disable routing immediately while leaving capture active. A write-cost kill switch deactivates capture and readiness atomically and requires a full restart of the build. Global read eligibility is the intersection of release gate, per-query flag and this database’s verified state, not a per-process cached boolean.

## 6. Scheduling, pacing and failure containment

`storage/message_search_index.py` is the operating precedent, **not** a suitable copy loop verbatim. It uses 16 backfill / 64 dirty rows, 256/64 prune scan/delete, 5 s passes, 10 ms yields (50 ms for background prune), 0.5–15 s exponential contention backoff and PASSIVE every 5,000 pruned rows. Its FTS copy reads text under `BEGIN IMMEDIATE`; v1 instead generalizes its read-only prune planning and replaces under-lock wide rechecks with the fence. The FTS document/journal/oversize fallback and SQLite ≥3.43 module gate are unrelated to v1 eligibility. `storage/sqlite_slimming.py` also shows bounded scans, `state_meta` cursors, a lease, cancellation, retention-policy checks and scheduled vs offline work. Do not inherit its 500-row write size or schedule an offline `VACUUM`.

- Wire `run_pass(engine, cancel_event)` into `core/controller.py::_run_background_storage_pass` after readiness, **before** the retention `not_due` early return. Reuse `get_cached_sqlite_engine`, the joined single-worker `trace-retention` executor and `_storage_maintenance_worker` cancellation/join. Set a separate `companion_pending` and next eligible monotonic time; include it in the minimum of backup/search wake deadlines (1 s while pending, 60 s idle; honor backoff). Do not tie progress to hourly retention. No extra service/thread, asyncio-loop SQL, per-request backfill or blocking startup hook.
- Cap a companion slice at ~1 s including yields; shorten or defer under foreground demand. Share a round-robin budget with FTS, backups, A7, retention and slimming. Preserve existing recovery/backup wakeups and retention cadence. If FTS is using its existing full 5 s passes, budget or alternate **historical** work rather than appending unlimited passes. Prioritize dirty FTS/live work. Permit only one heavy historical producer at a time; a process-local flag is not a cross-process lock. Share an existing ownership/lease boundary with manual jobs or defer them; durable CAS remains the correctness guard. Disable online construction outside WAL or on unsupported/unsafe linked SQLite builds.
- Factor `_capped_busy_timeout` into a common worker helper. On a clean checked-out connection outside a transaction save and cap to `min(previous,50)` ms before reads/lock acquisition. Restore in `finally` after rollback and before pool return, invalidating on restore failure; remove any temporary progress handler too. Never change a caller’s timeout, pool durability or globally raise the 5 s default. Avoid waiting for an exhausted foreground pool. On `SQLITE_BUSY` including `BUSY_SNAPSHOT`, abort the batch, persist nothing, release the connection and return pending with 0.5, 1, 2, 4, 8, 15 s capped backoff plus bounded jitter; clear streak after success. A persistent `LOCKED`/schema error needs diagnosis, not a tight retry.
- Separate monotonic acquisition-wait timing from begin-success→commit-return timing (a conservative proxy, may include post-commit checkpoint work). Record also a competing writer’s wait. Yield via `cancel_event.wait` for ≥10 ms between batches, increasing toward 50 ms or more under pressure. Halve caps after >10 ms, pause on ≥20 ms and resume smaller only after cooldown; repeated overruns at one row disable that job. Grow slowly only after sustained low lock time and normal foreground p99. Cap rolling writer occupancy (initial target ≤10% across passes); never force progress through continuous load. Check cancellation before reading, acquiring, applying and committing; leave the last good prefix, release the connection and join. A system I/O stall remains non-preemptible.
- Respect writable WAL `synchronous=NORMAL` and stronger FULL paths, 4,096-page autocheckpoint (~16 MiB at 4 KiB), 64 MiB journal size limit **on reset**, and the existing controller’s five-minute sweep (`checkpoint_sqlite_wal` can follow PASSIVE with bounded TRUNCATE). Worker: PASSIVE only, outside transactions, every ~5,000 mutations or on rising WAL pressure, rate-limited; record busy/log/checkpointed frames. PASSIVE can still do I/O and may leave uncheckpointed frames even with a zero busy field. Monitor `log−checkpointed` and its trend rather than treating retained file length as a hard cap. Slow at ~4,096 outstanding frames; pause at ~16,384 at 4 KiB or persistent nonprogress, resuming below the low watermark. Do not fight pinned readers with RESTART/TRUNCATE, disable autocheckpoint, or add a second uncoordinated checkpoint loop. [S1, S6]
- Preflight **optional** work after readiness: measure free bytes on the actual volume, page size, current WAL and estimated growth from a bounded sample and known workload distribution. Reserve projected remaining allocation plus WAL/checkpoint and COW headroom and a separate foreground floor (initially max of 512 MiB or 10% of database bytes, tune on clone). Recheck every slice; if uncertain or low, defer or deactivate before foreground space is endangered. Fence growth while rolled back is possible for the unprocessed key range; coalescing and the upper bound reduce it but are not a quota. A stale client cannot run a new low-space monitor. Never promise zero disk pressure under arbitrarily long rollback. `FULL`, `IOERR`, corruption or trigger failure are not “busy”; roll back, stop optional work, surface existing storage faults, and avoid an automatic retry storm. Already committed canonical changes must never be silently reverted by a restore.
- Instrument fixed operation names via `track_read_op`/existing metrics: phase, counters, throughput, read ms, acquire/hold histograms, WAL backlog, reason codes, parity failures, throttle and fallback rate. No message text, IDs/cursors, SQL parameters, raw exceptions or payloads in logs. Keep ordinary status constant-cost. The ledger is not a place to record per-batch telemetry.

**Engine qualification is separate from SQL grammar.** Upstream SQLite documents a rare WAL-reset race involving concurrent writers/checkpointers, fixed in 3.51.3 and later, with 3.50.7 and 3.44.6 backports. Record `sqlite_version()`, `sqlite_source_id()` and vendor patch evidence for actual packaged runtimes; do not infer safety from the Python version or from trigger syntax support. Require a confirmed fix for the additional concurrent WAL workload, coordinate with the existing checkpoint owner, and defer optional online work on unqualified engines. This is not a change to old-reader admission. [S1]

## 7. Query cutover without changing meaning

**One route, one snapshot, one authorization result.** Use the caller’s real SQLite transaction if present. Otherwise pin a read transaction explicitly or use the read-only nested savepoint pattern in `messages_service.search_messages::load_rows` (test sqlite3 legacy mode, query-only connections, nested caller rollback). Check the durable state row and schema cookie **inside** the same snapshot as every candidate query and any follow-up visibility lookups. If the flag is off, the generation unrecognized, or `active != 1`, `ready != 1`, phase not `ready`, state absent or metadata ineligible, call the **unchanged current query**, not a hybrid partial count. Catch only defined optional-path availability errors before returning anything; repeat the whole read with the same access predicates on the legacy path. Do not hide ledger corruption or retry a partially executed write. A fallback inside a caller-owned transaction must not commit or roll it back. Avoid a savepoint that becomes the transaction owner around DML.

Factor `storage/messages_service.py` at the relation/predicate boundary: for the ledger apply `author='agent' AND read_at IS NULL`; for v1 those two predicates are already guaranteed. Parameterize column references in `_unread_platform_filter`, `_session_not_excluded`, catalog and notice builders consistently to avoid a silent Cartesian product with `messages`. Keep the same Python aggregation and reader scopes. Do not store badge totals, hidden-session lists, user-specific access, notification preferences or a single interpretation of type in triggers.

| Consumer | Exact fast path | Semantics that must remain |
|---|---|---|
| `unread_summary` | One `UNION ALL` arm per `types_with('unread')`, pinning platform/type, grouping `(scope_id,session_id)` or `(platform,scope_id,session_id)` using `ix_mov1_scope`. | Current catalog is `result`. Keep `HAVING` exclusion, hidden IDs and null-session behavior; accumulate by **message scope** separately from per-session **readable session** checks. Preserve allowed-scope empty list, visible Bots, 500-key chunks, orphan and archived/background behavior. |
| `unread_counts` | Scope grouping over `ix_mov1_scope`, non-null allowed scopes only, same session exclusion and hidden logic. | Only catalog arms. No workspace notice contribution. Preserve null-session scope counts. For all platforms, group per platform then sum in Python if needed to avoid a cross-platform sort. |
| `unread_counts_by_session`, `total_unread`, categories | Pin platform/type, `ix_mov1_session`, non-null sessions grouped as today; add equality for `only_session`. | Restricted readable-session filter, visible Bots, hidden sessions, unrestricted orphan semantics and category split stay live. `platform=None` discovers actual platform keys via existing recursive MIN seeks on v1 in the same statement. No hardcoded list or `DISTINCT` over history. |
| Reserved workspace notices | Keep a **separate** legacy notice arm initially; or probe v1 by platform/type/reserved session, then PK-join only those IDs to the ledger for the exact `json_extract(metadata_json, …)=1`. | Only when `notify` is not already a catalog unread type. Session-only contribution to summary, hidden/visibility rules intact. Metadata-only changes take effect immediately. Never parse metadata in a trigger or fetch JSON for all open rows. |
| `list_inbox_sessions` / `get_inbox_session` | Replace only `_unread_count_expr` correlated probes when qualified. Retain supplied `unread_by_session` map fast path; when no platform, use a tested session seek or stay legacy. | Keep preview/activity/input/settling partial indexes, post-LIMIT page work, `unread_only` placement before ranking, category, cursors and `limit+1`. A post-commit publisher needs preview and count from one statement; no second badge fetch on a different snapshot. `list_messages_for_inbox_scope` remains history. |
| `session_unread_summary` | Keep legacy initially. Consider a session-ordered v1 candidate seek only if the context can be proved unmasked. | `context_visibility.visible`, `_history_order` including rewritten transcript time, access, first unread ID and tie order are not encoded in v1. No visibility bypass. |
| `has_unread_for_mark_read` | `SELECT 1` from `ix_mov1_mark`, session equality and optional order bound, `LIMIT 1`. | **All agent types and platforms**, including internal assistant rows. No badge/catalog/scope predicate. Anchor lookup is by ledger ID, even if the anchor is not open; a missing anchor means no cutoff as today. |
| `mark_session_read` | Keep the existing single ledger `UPDATE` and count first. Benchmark the optional bounded candidate-ID update below independently. | Ledger authoritative, triggers synchronous, preserve returned number of affected messages, timestamp and post-commit notification semantics. A write never acts on IDs from the earlier read-only probe. |

Illustrative plan kernels, with the existing access clauses added by the query builders:

```sql
SELECT o.scope_id,o.session_id,count(*) FROM message_open_v1 AS o
 WHERE o.platform=:p AND o.type=:kind GROUP BY o.scope_id,o.session_id;
SELECT o.session_id,count(*) FROM message_open_v1 AS o
 WHERE o.platform=:p AND o.type=:kind AND o.session_id IS NOT NULL
 GROUP BY o.platform,o.session_id;
SELECT 1 FROM message_open_v1 AS o
 WHERE o.session_id=:s AND o.order_at<=:anchor
   AND (o.order_at<:anchor OR (o.order_at=:anchor AND o.message_id<=:until))
 LIMIT 1;
```

The anchor is `coalesce(delivered_at,created_at)` from the source. Omit **both** cutoff clauses for absent/missing anchors. Preserve the redundant upper bound so the planner can range-seek before resolving ties. Match the current `vibe/ui_server.py` transaction shape: first authorize and check the no-op case in a read snapshot, no writer for no-op; for a change compute only the affected session’s prior badge, update, commit, **then** compute all-session summaries and Bot classification on a fresh reader. Badge delta is not SQL rowcount.

**Optional write optimization:** only inside an already reserved writer transaction, recheck readiness and resolve the anchor afresh. Select the ordered matching IDs from v1 up to a small bound + 1 (e.g. 129). If ≤128, fully materialize that immutable vector before updating `messages WHERE id IN (...) AND <the complete current _mark_session_read_filters>` with the same `now`; otherwise run the existing authoritative SQL once. Keep the original writer if acquiring the reservation would lengthen a normal transaction without a measured win. Never stream a cursor over a table its own triggers are deleting from, never split an atomic user action into separately committed windows, and never retry a non-idempotent notification. Check `EXPLAIN QUERY PLAN` for the actual UPDATE (including trigger costs); an IN list does not guarantee PK seeks. On a stale promoted transaction roll back/retry the whole unit through the existing owner or return the normal error. This path cannot eliminate the cost of rewriting wide rows.

**Why a speedup is not a given:** the present `ix_messages_unread_scope(platform,type,author,read_at,scope_id,session_id)`, `ix_messages_unread_session(platform,type,author,read_at,session_id)` and `ix_messages_mark_read(session_id,author,read_at,coalesce(delivered_at,created_at),id)` are already selective and often covering. B3c can shrink tree height, cache footprint and key width, not reduce a count of K genuine open results below O(K). Mark-read’s leading `session_id` is already effective. Existing rc7 `_open` trees may further erase the gain. Record end-to-end benefit **including** state lookup, session visibility, follow-up queries, cache competition and extra writes. If only badges benefit, compare a smaller non-assistant badge-only design keeping mark-read entirely on legacy; that is a different descriptor with a different contract, not a silent filter in this one.

## 8. Reference cost model and the 669k interaction

These are deliberately reproducible **sizing assumptions**, not claims about any particular device’s page distribution or throughput. Let N = 1,180,000, U = actual open agent rows, S = 256 raw keys/page, W = 128 open keys/transaction after ramp-up. Estimate U from the clone’s current predicates before allocating; do not count the live table at startup.

| Quantity | Calculation / implication |
|---|---|
| Backlog reads | `ceil(N/S)=4,610` pages of keys per pass. Copy all three access paths in **one** source walk, then one independent bounded verification walk. No three separate scans. |
| If U ≈ 669,000 | ~5,227 full 128-row writes; ~5,227–9,837 prefix commits depending on page boundaries before throttling, plus ~4,610 small verification progress updates. At W=64 allow ~10,454 open batches before splitting overhead. Highly clustered IDs, widths or pressure can change this. |
| Working storage | Assume 300–500 allocated bytes/open row including table, text PK, three indexes and fill factor: **~191–319 MiB** at 669k; ~338–563 MiB if all N qualify. Add fences, COW, WAL, backups and reserve. Inspect `dbstat`/page and freelist deltas on the clone; deletion frees space for reuse, not necessarily filesystem shrinkage. |
| Source reads | At 1–3 effective 4 KiB page visits per source key, ~4.5–13.5 GiB/pass, ~9–27 GiB logical across both, plus index and shadow traffic. Cold random PK fetches can exceed this model, warm physical reads can be much smaller. |
| SSD writes | For 30–150 dirty 4 KiB frames/copy commit, cumulative WAL ≈ commits × frames × (4,096+24) ≈ **0.6–5.7 GiB**, not simultaneous WAL length. Add ~18 MiB if each verify checkpoint dirties one state page, live DML/fences, and checkpoint rewrites (potentially another order of the same bytes). Poor locality can exceed this range; device amplification is not derivable from DB growth. |
| Time model | Allow 60–180 s **per pass** for key-ordered read/compare vs ~50 s sequential native build reference; 3–8 ms per copy commit, ~1 ms per verify commit, 10 ms initial yields. About 120–360 s scan + 16–79 s copy writes + ~5 s verification writes + 98–145 s yields = **~240–590 s active slice time**. One second work / one second between passes gives ~8–20 min. Round to **10–30 min** with checkpointing, scheduling and moderate contention; 10% writer-duty cap, FTS competition, persistent busy, extra verification or low space can extend it to hours or pause it. Shadow soak and release qualification are separate. |

**A7 is not a prerequisite, and not an indexing operation.** Current `storage/agent_transcript.py` uses `read_on_insert` for internal `assistant` responses; `messages_service.append` stamps only when requested and no explicit read time exists. `reset_read_on_promotion` can reopen newly visible replies/errors/workspace notices. This is not proof that 669k historical unstamped rows can be automatically acknowledged. Treat that number as the 669k backlog scenario; classify by actual author, type, platform, session, promotion eligibility and reader semantics on the clone. Unstamped does not mean badge-eligible; today `types_with('unread')` includes `result`, not ordinary hidden assistants. **It does mean mark-read eligibility for agent rows in a matching session.**

- If product semantics independently permit A7, prefer finishing its validated, resumable historical batches **before** activating v1. Recheck the exact source predicate at mutation time so a concurrent promotion never gets acknowledged. Qualify older binaries’ promotion behavior after a stamp, including 3.2.14; do not assume they implement the new reset rule. A semantic incompatibility can require a separate rollout/epoch. Do not stamp rows just to make a benchmark faster.
- If A7 closes fraction f of 669k genuinely open keys, save roughly f × 191–319 MiB of projected storage and f × 5,227 full open batches in that scenario, not the two bounded source walks. If U falls to 10k, roughly 3–5 MiB of projected storage remains, but the scan still visits N keys. A7 itself rewrites wide rows plus existing indexes and WAL; budget that independently.
- If A7 is absent or postponed, build correctly with all open rows or decline B3c on cost. If it overlaps, ordinary UPDATE triggers remove affected rows and fence unprocessed keys. Correct but expensive: a large cohort can be inserted then deleted, or create many fences. Serialize maintenance via the shared budget, never two racing backfills. Old binaries may create new unstamped rows even after A7; no one-time completion receipt is proof that assistants can be excluded.

## 9. Evidence gates and PR sequence

### Mandatory performance gate, before any default activation or read switch

Use **authorized, disposable, consistent copies** of the real 17.3 GiB home, isolated from the service, plus representative platform fixtures. No raw copy of an active main file, remote upload, production tracing, or synthetic load on a live desktop. PR 0 stopped after the first clone failed the gate. Record source revision, schema/index names, `table_xinfo`, runtime build and patch level, page size, `dbstat` distribution where available, open cardinalities, freelist, WAL/cache/durability settings, hardware, storage type and whether the OS cache was actually cold. Compare identical initial contents with and without rc7 optional trees, with and without independently authorized A7 data, under real session skew and bursts. Use an isolated approved benchmark environment for load; do not equate a fresh connection to a cold disk.

1. Baseline unmodified legacy; then schema installed/inactive, active during copy, active during verify, ready/legacy routing, ready/accelerated routing, and disabled again. Separate DDL-only time, full migration delta, service readiness, worker elapsed/active time and long-term steady-state cost. Alternate A/B order, warm up, run multiple independent trials; collect at least 10,000 foreground transactions for tail estimates and report counts, p50/p95/p99/max, throughput, confidence/noise and failures. Retain only redacted metrics and plans.
2. Exercise real service boundaries: unread scope/session/summary, all platforms and restricted views, one/large/no-unread session, first unread, inbox first/next page with and without unread map, no-op and changing mark-read with tied/missing cutoff, single and burst appends, delivery update, suppression promotion, deletes/cascades, simultaneous event and run writers, ordinary checkpoint sweep and FTS work. Capture plan and bytecode on actual parameterized statements with and without statistics. Require bounded searches on growing tables, no history sort or table fetch for covered catalog arms, session-constrained probes and no new input-size-dependent UI/controller-loop work. Never run full `ANALYZE` of history at startup.
3. **Proposed pass criteria:** zero parity/access mismatches, new busy failures, missed writes or migration-history scans; no planned startup pause, aim <1 ms empty DDL and <20 ms p95 incremental revision wall time on reference SSD measured separately; worker p99 hold ≤10 ms and observed max <20 ms; competing foreground write p99 increase ≤5 ms and ≤20% for baselines ≥5 ms; steady-state representative append p95 increase ≤10% and p99 increase ≤2 ms, throughput loss ≤5%; no sustained WAL backlog or space-floor breach. For a default read switch require ≥20% **and** ≥5 ms p95 improvement in at least one common affected end-to-end operation, with no material regression in the others (flag >5% and >1 ms). Also compare low-volume and rc7-already-indexed homes; only enable cohorts that benefit. If too noisy, repeat or fail closed. These are proposed engineering gates, not published performance claims.
4. **No win → no rollout.** Measure before committing to permanent capture. If an idle trigger bundle alone misses the write budget, do not ship it. If active cost fails, consider a journal-only prototype with bounded overlay/full fallback, or abandon the descriptor. Never hide the issue by removing legacy indexes from the benchmark while older clients still require them.

### Verification matrix

| Contract / adversary | Required evidence |
|---|---|
| Startup and Epoch 4 | Fresh, populated, unversioned head-shaped, supported pre-cut path, rc7 extra-index and no-op 0129 shapes. Capture emitted operations; no history `OpenRead`/walk/rewrite for the new DDL. Guard rejects altered body/target, extra SQL, missing trigger, bad `UPDATE OF`, different timing, unique/indexed target changes, future builds on populated v1. Crash before and after revision commit: old or complete new stamp/schema, never partial. |
| Actual step-back | Extend `scripts/sqlite_predecessor_contract.py` after the exact-candidate nonmutating read proof and before synthetic future controls. Install actual immediate published predecessor **and separately** v3.2.14, relevant 3.2.15 RC variants and stable when published. On a disposable fixture prove candidate → ready → old open/read/append/update/delete/mark/promote/cascade with no candidate worker → candidate re-open. Repeat at inactive, mid-copy, verify, and during mixed connections. Check backend-visible results and physical projection independently **before** any repair. Preserve same inode, epoch, stamp, unknown columns/JSON/defaults, importer receipts, backups, capacity and unsupported-epoch refusal. Negative control: remove one trigger or deliberately corrupt a projected field; the harness must fail. |
| Trigger boundaries | OLD/NEW combinations, session/scope/id moves, read→unread, user↔agent, metadata-only notice updates, content-only update with FTS active, same and changed IDs, conflict-ignore/upsert, multirow transactions, FK cascades, failed constraint, rollback/savepoint. Recursion and legacy-alter on/off. Explicit negative `REPLACE` demonstration plus writer inventory enforcement. Test SQL grammar on oldest supported SQLite and actual patched production runtimes on Windows, Linux and macOS. |
| Interleavings and crashes | Barriers between read and apply: old writer closes/deletes/reuses ID, opens behind cursor, inserts above high, moves across cursor, flips twice. Two workers, kill before/after state+data commit, mid-drain/verify, ready publication, reset, restore and stale CAS. Check full bidirectional equality independently; no durable stale activation, no infinite retry of an empty/sparse range. |
| Read routing | Flip ready to off between admission and SELECT (same snapshot must remain correct), nested transaction preserves caller rollback, no-op under held writer, query-only connection, missing optional index/state, malformed generation, changed schema and replacement inode. All scopes, null placement, orphans, workspace notice, hidden Bots, archives, masked history, platform-less queries, current/future catalog, cursor ties, counts and notifications match legacy. |
| Resource failures | Foreground writer holds lock >50 ms; capped timeout restored or pooled connection invalidated, jitter/backoff and shutdown join observed. Long reader pins WAL, busy checkpoint, disk reserve failure, `SQLITE_FULL`, cancellation during scan/commit, FTS and slimming overlap. Verify logs have no payloads. Instrument acquisition and lock dwell separately plus live p99 while building. |

Extend owning tests rather than creating a duplicate harness: `tests/test_sqlite_migration_policy.py`, `test_migration_release_guard.py`, `test_sqlite_predecessor_contract.py`, `test_sqlite_compatibility_epoch.py`, `test_sqlite_no_copy.py`, `test_messages_open_partial_indexes.py`, `test_message_search_index.py` patterns, `test_mark_read_perf.py`, `test_unread_counts_and_mark_read_perf.py`, `test_inbox_perf.py`, `test_messages_service.py`, `test_agent_transcript.py`. Retain legacy-plan assertions when off; add paired ready-plan and adversarial worker tests.

### Delivery and retirement

- **PR 0 — evidence before schema.** Baseline clone, capture SQL and plan/latency distributions, audit every writer/conflict mode, demonstrate viable shadow and A7 sensitivity in disposable fixtures. If existing paths meet the need, stop here.
- **PR 1 — expand, shadow-only.** Frozen schema/trigger proof, Alembic, model and predecessor classification, admission validation, real old-writer probes, tests and compatibility docs in the same change. Inactive by default. No startup DML. Do not ship a proof exemption detached from its actual migration.
- **PR 2 — build and verify.** Shared budgets, typed B3c worker, reset/fence/verification, observability, failure recovery and shadow comparison. Enable only in qualified trials. Run the full clone matrix before default background activation.
- **PR 3 — guarded reads.** Per-consumer cutover, sampled parity, disable and repair path, release rehearsal on exact candidate. Start with the query that won. Leave actual UPDATE and masked history on legacy unless independently qualified. Never depend on a new index being available at first open.
- **PR 4+ — retire only if safe.** Keep `ix_messages_unread_scope`, `ix_messages_unread_session` and `ix_messages_mark_read` through every supported predecessor that needs their performance. Require a rollback floor **past the first version that maintains the companion**, with all remaining readers actually able to use it. An immediate predecessor proof alone does not revoke older Epoch-4 readers. Confirm no hard pins, no legacy plan regressions, and a bounded alternative for every fallback, including a fresh upgrade skipping straight to that release, off/failed/reset, read-disabled and unsupported runtimes. A startup drop cannot assume each DB has finished a background build. **With the fallback in this proposal those conditions are not met; keeping the indexes indefinitely is valid.** If the floor needs enforcement, use the project’s separately approved compatibility boundary, not a semver guess.
- Current `_ADDITIVE_INDEX_DROPS` does **not** include these pairs; 0127 removed the differently named `ix_messages_scope_unread`. Only after the conditions above add exact reviewed table/index pairs with literal `op.drop_index(...,table_name='messages',if_exists=True)`, update metadata, plan tests and release controls. Benchmark **<200 ms per drop** and cumulative cold startup on clones: freeing a B-tree can touch many pages and WAL, and `secure_delete`, freelist and auto-vacuum settings matter. This is a target, **not** an O(1) promise and not a <20 ms live operation. If it misses the budget, retain or retire only in explicit offline maintenance. Never schedule live monolithic DROP, auto-recreate via downgrade, or count freed pages as immediate OS space. Treat rc7-only `_open` retirement as a separate decision.

## 10. Reuse beyond messages; when to narrow the ledger

**Decision procedure for a new hot query**

1. Specify the actual predicate, order, maximum result size, writer population and reference answer. Capture real parameterized plans, cold/warm latency and call frequency. Try an existing index, keyset bound, distinct disjoint seeks, deferred payload fetch or better query shape first.
2. For a new empty table or genuinely small/narrow non-heavy table, ordinary literal additive DDL plus cold-copy timing is simplest. For any `STARTUP_MIGRATION_HEAVY_TABLES` member, FTS shadow family or similarly growing new relation, no startup index build or history mutation. Width alone is not permission; measure cardinality growth and lock time.
3. For a sparse, simple, frequent access path, stable source PK and affordable insert/update charge, use A. Version the descriptor and pin a separate exact trigger proof. For expensive tokenization, hydration or joins prefer journal-only plus exact bounded reconciliation/legacy fallback; a DB trigger should do no parsing, external I/O, recursion or payload reads. If many projections duplicate most rows or hot work repeatedly rewrites large payloads, prioritize C. For an infrequent native-only index that cannot justify permanent DML, use D. **None** of these optional projections should be the sole authority for uniqueness, FK enforcement, ownership, authorization, payment, delivery or deletion.

A descriptor must supply: source identity and stable total key order; inclusion predicate P and all dependencies (including OLD→NEW, FK actions and alternate unique conflicts); compact column mapping; allowed indexes and endpoints; complete trigger and schema proof; bounded copy, CAS/apply and verifier; query-specific fallback, post-join visibility and plan tests; space and contention thresholds; explicit compatibility, reset and retirement policy. No cross-table invalidation by accident: project only source-owned facts and rejoin live policy, or define and prove capture on **each** dependency. Evolution uses v2 empty objects, separate generation, shadow parity and readers; do not change v1 semantics under older readers. Budget dual maintenance or disable only after every supported reader falls back correctly.

| Heavy source | Illustrative future access path, not a mandate to add one | Particular proof / avoid duplication |
|---|---|---|
| `agent_events` | `event_locator_v1(event_id PK,session_id,run_id,event_type,visibility,created_at)`, seek `(run_id,event_type,created_at,event_id)` for a measured narrow set with a run. | Keyset `id`. Preserve existing session/type, turn sequence, context and trace-retention paths. Include session SET NULL, scope cascade, event rewrites and retention deletes; coexist with Skill GC. Do not hydrate `content_json` in triggers. High-volume traces may favor a dirty journal or no projection. |
| `message_deliveries` | `pending_attempt_v1(delivery_id PK,state,session_id,current_attempt_opened_at,version)` for a measured due-attempt scan ordered by `(state,current_attempt_opened_at,delivery_id)`. | Keyset `id`. Define active state membership from the shared state machine, not a hardcoded partial list. Recheck canonical state, attempt ID and version at dispatch; never authorize work from the projection. Preserve dedupe/turn constraints and hard `ix_message_deliveries_turn`/`ix_message_deliveries_recovery_owner` paths. `snapshot_json`, dispatch, receipt and history remain canonical. |
| `agent_runs` | `active_run_v1(run_id PK,agent_name,status,updated_at,session_id)` with `(agent_name,status,updated_at,run_id)` for measured live-by-agent probes. | Keyset `id`. Account for completion, cancellation, callbacks, revival, session reassignment and deletion. Compare existing status/created, type/status, agent/created and updated indexes first. Frequent status/updated churn may outweigh benefit; retain authoritative run claims. |
| `payload_blobs` | Normally no companion: `sha256` PK already serves bounded hydration. For a proved age/size listing only, a `blob_meta_v1(sha256 PK,created_at,raw_bytes,codec)` relation ordered by `(created_at,sha256)` avoids reading `data`. | Keyset `sha256`; random order may be expensive. Do not hash/decompress in a trigger. **Not** a reference count or proof a blob is safe to delete. Never infer reachability from a missing optional row. |
| `message_search_documents`, `message_search_fts*` | Retain 0086 journal + post-ready FTS implementation. | Do not install triggers on internal virtual-table shadows or expose them as canonical storage. Reuse pacing, not B3c’s direct maintenance for tokenization. |

### C: staged narrow canonical representation

`20261209_0110_payload_blobs.py` and `storage/payload_blobs.py` provide a useful **reader-first** precedent, not an existing generic message splitter. `compact_tool_result` can store a canonicalized compressed tool-result payload keyed by digest when it shrinks, retaining a SQL-visible skeleton. Hydration checks codec, a bounded size (32 MiB in this implementation), length and digest; batching avoids one query per result. The model still describes cold event payloads. Do not assume all messages have hydration support or that every writer invokes compaction. Slimming’s thinking/cache/catalog/audit work and cursor controls are useful precedents, not automatic permission to change content semantics.

1. Measure `dbstat` overflow pages and hot row width first. For an eventual physical split, keep the authoritative `messages` PK/identity/ordering/status/visibility facts, stable turn metadata and small SQL-visible skeleton in-row, and put large fields behind a typed content row keyed by message ID or a versioned blob reference. Target common records well below U−35 (e.g. p99 <1–2 KiB at 4 KiB); test tails rather than promising arbitrary identifiers fit. Avoid needless JSON reserialization or deduplication when exact raw bytes/opaque extensions matter.
2. Inventory every raw `content_text`, `content_json` and `metadata_json` consumer before suppressing inline copies: existing LIKE fallback and FTS journal, `ix_messages_turn_id` expression, notice/detached/fork flags, catalog and context reconstruction, preview, export, replay, edit, archive, restore and read-only views. A skeleton cannot silently break search or old expression indexes. Readers must accept mixed inline and referenced forms, hydrate in bounded batches with integrity checks and fail closed on missing data. Writes of payload and reference commit together. Resolve source edits after rollback using explicit representation/version ownership, never an ambiguous preference for stale side data.
3. Ship compatible readers and optional shadow copies first, inline data still authoritative. Advance a **separate, reviewed representation boundary** with released-reader evidence and backup/restore plan before any incompatible suppression; support for 3.2.14/15 is incompatible with simply nulling old content today. Gate writes and history conversion independently. After permission, prefer new writes first, then tightly budgeted cold-row conversion with read-outside-lock, unchanged-source token check, atomic blob+pointer commit and crash resume; no startup rewrite. Prove deletion/GC reachability, retention and restore before reclaiming bytes. Defer large compaction to offline maintenance; reuse free pages or existing bounded incremental-vacuum policy rather than forcing `VACUUM` live.
4. Keep A’s projection independent of payload representation. If only wide data moves, no v1 projection changes; if projected semantics change, version and reverify. Measure native builds on matched narrow vs original **offline** copies before quoting a factor. Narrowing improves future reads and writes; it does not make long native DDL online.

## 11. What was verified for this proposal

**Source review:** `storage/{models,messages_service,message_search_index,migration_policy,migrations,compatibility,db,backups,payload_blobs,sqlite_slimming,agent_transcript}.py`, `storage/alembic/env.py`, revisions 0086/0110/0129 and the rc7 0129 body, `core/controller.py` maintenance, `vibe/ui_server.py` mark-read transaction boundary, `vibe/message_types.json`, `scripts/sqlite_predecessor_contract.py`, related tests, `docs/maintenance/sqlite-compatibility.md` and `docs/plans/message-search-fts5.md`. Local tag reads of `v3.2.14` and `gh-v3.2.15rc8` covered release switches, epoch support and mandatory-index admission. Direct replacement searches included rc7. This does not establish deployed library versions or cover dynamically generated SQL.

### Replacement-writer audit (PR 0)

For each revision, enumerate the tracked Python sources under `storage/` (including Alembic history), `core/`, `vibe/` and `modules/`. Search the Git trees for replacement conflict policies, SQLAlchemy prefixes, trigger settings and direct DML. Inspect the Python AST for SQL strings (including multi-line statements), interpolated targets, table methods, statement constructors and import aliases. Review replacement occurrences independently of the spelling of the target: a helper or a dynamically selected table could otherwise hide it.

| Tree | Python files reviewed | `INSERT OR REPLACE` / `UPDATE OR REPLACE` / `REPLACE INTO` targeting `messages` | Replacement prefix targeting `messages` | Unresolved replacement targets |
|---|---:|---|---:|---:|
| `origin/master` at `a3167f9cc5` | 983 | 0 / 0 / 0 | 0 | 0 |
| `v3.2.14` at `6bb74a01ac` | 940 | 0 / 0 / 0 | 0 | 0 |
| `gh-v3.2.15rc8` at `d690dc9b7c` | 975 | 0 / 0 / 0 | 0 | 0 |

- **All four replacement sites in each tree target `state_meta`.** The three literal inserts are in revision 0107, `storage/device_health_address.py` and `storage/device_legacy_attach.py`. The sole `prefix_with("OR REPLACE")` is on `state_meta.insert()` in `storage/importer.py`. Other prefixes are `OR IGNORE` or `MATERIALIZED`. No `messages` schema-level replacement policy or production trigger-disabling override was identified.
- The direct Message insertion paths use ordinary INSERT in `storage/messages_service.py`, `storage/message_deliveries.py`, `storage/device_legacy_notice.py` and `modules/agents/vibey/context_save.py`. Ordinary updates cover transcript sequences, promotion, mark-read, answers, IM replies, retry, mirroring, usage probes, tool activity, slimming and, after 3.2.14, envelopes. The `_messages` alias in `core/message_mirror.py` uses `_sa_update`; `messages_table` in `core/session_handoff.py` is read-only. Historical migration and repair SQL uses plain writes, not replacement. Deletion by FK cascade must still be tested.
- Reviewed interpolated DML in revisions 0008, 0032, 0058 and 0072, device cutover/evidence/erase and home relocation. These use plain DML or `OR IGNORE`, not a dynamic replacement writer. A wider repository search also finds an example worker writing its own `limits` table, not the ledger.
- `tests/test_messages_replace_guard.py` makes the source guard repeatable for these packages and reproduces the lost DELETE with recursion OFF versus ON. It rejects unresolved replacement targets and unreviewed dynamic SQLAlchemy prefixes. This is a static inventory of the specified revisions, **not** proof about arbitrary generated SQL, third-party clients, released wheels or future code paths. Require actual old-writer traces and the full round trip before activation.

**Focused, disposable SQL check:** ran the DDL, trigger, copy-read and guarded-insert SQL from this document against a small, simplified `messages` fixture on SQLite **3.50.4**, using two sequentially interleaved connections to an isolated WAL database. With recursion/legacy-alter settings both off and both on, inactive capture was inert. After the worker fetched its page, the other connection changed read state, deleted and reused keys, moved an ID, changed ordering/type/platform/author, cascaded a scope delete, inserted above the high key and toggled a stamp repeatedly. Applying the stale page matched an independent ledger projection. Ready-state changes, transaction rollback and a concurrent commit during a pinned read snapshot also matched. Three representative plan kernels used covering searches on `ix_mov1_scope`, `ix_mov1_session` and `ix_mov1_mark` (including an order range). The **negative control reproduced a stale row** when `INSERT OR REPLACE` displaced a different ID via a unique key with recursive triggers off; with recursion on the delete fired. This is why safe-writer evidence is a release blocker, not a footnote.

This small SQL check exercised neither concurrent checkpoints nor packaged engine qualification. No application code, policy, migration or production database was changed. The initial check did not include installed-wheel rollback, full integration/CI, a crash harness, a real clone benchmark, a stress run or live observation. The later PR 0 measurements below are separate from the proposed targets and modeled estimates.

### Primary technical references

- **S1** — SQLite, *Write-Ahead Logging*, §§2.1–2.3, 3, 9 and 11 (concurrency, checkpoints, WAL-reset fixes); *Isolation In SQLite* (snapshot promotion); C interface `sqlite3_wal_checkpoint_v2`.
- **S2** — SQLite, *CREATE INDEX*, *Transaction*, and SQLite upstream `src/build.c`, `sqlite3RefillIndex` and its caller in index creation (scan, sort, schema publication).
- **S3** — PostgreSQL, *CREATE INDEX*, “Building Indexes Concurrently”.
- **S4** — SQLite, *Database File Format*, §§1.6–1.8 and 2.1–2.5 (payload distribution, overflow links, record order and secondary keys).
- **S5** — SQLite, *Online Backup API*, *How To Corrupt An SQLite Database File* §§1.2–1.4 and 2.5, and *Database File Format* §4 (physical WAL frames).
- **S6** — SQLite, *PRAGMA Statements*, entries `data_version`, `schema_version`, `legacy_alter_table`, `recursive_triggers`, `busy_timeout`, `wal_checkpoint` and `journal_size_limit`.
- **S7** — SQLite, *CREATE TRIGGER* §§2–2.1 and TEMP trigger discussion; *The ON CONFLICT Clause*, REPLACE semantics.
- **S8** — SQLite C interface, `sqlite3_changes` and `sqlite3_total_changes` (direct vs auxiliary changes).
- **S9** — SQLite, *VACUUM*, rowid stability caveat for tables without explicit integer primary keys.

## PR 0 real-clone decision · 2026-12-21

**NO-GO for PR 1 (`message_open_v1`).** The authorized disposable clone had 1,181,048 messages and `rc7_extra_indexes = 0`. Of 704,045 open agent rows (59.6% of all messages), 672,257 were `assistant` (95.5% of open agent rows). Open `result` (30,120) and `notify` (786) represented only 2.5% and 0.07% of **all messages**, respectively.

Results matched. Warm storage medians (31 samples per path, same ready clone) compare legacy SQL to the **companion prototype**, not to the subsequent SQL-only changes:

| Operation | Legacy → companion (ms) | Change |
|---|---:|---:|
| `unread_summary` | 17.04 → 16.69 | −2.1% |
| `unread_counts` | 30.52 → 30.04 | −1.6% |
| `unread_counts_by_session` | 16.42 → 15.71 | −4.3% |
| `has_unread_for_mark_read` | 0.007 → 0.009 | +0.002 ms |
| `mark_session_read` (16 of 21,418 open rows in one Session) | 30.58 → 4.87 | −84.1% |

DDL took 1.03 ms, but copying took 624.0 s and verification another 47.1 s, with a +257.6 MiB used-page delta. Writer lock dwell was 2.49 / 8.06 / 40.93 / 145.66 ms (p50 / p95 / p99 / max). **146 chunks took ≥20 ms**, missing both gates (p99 ≤10 ms and max <20 ms). Active triggers raised median DML time versus no triggers: close +32–41%, reopen +39–47%, reorder +62%.

The mark-read gain did not justify that cost. Use the existing indexes instead: select matching IDs before stamping, check Session exclusion once per group or target, and share one unread summary for SSE. Retain this zero-downtime indexing pattern and `tests/test_messages_replace_guard.py` for future candidates that pass a real-data gate.
