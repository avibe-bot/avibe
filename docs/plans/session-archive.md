# Cold Session archive

A growing history makes even copying the local registry expensive. Keep session identity and search words in the registry; store older, idle conversations in a compressed sibling. This is a storage choice, not the `archived` lifecycle state. No new setting.

## Delivery and checks

1. Establish the read format, integrity checks and **paired** backup boundary. No data movement, hot DDL or change in reader epoch. A snapshot between the two commits must restore every row. Exercise daily and migration snapshots including fallback, missing/corrupt cold files, retention, failed publication, interrupted restore and the device restore veto on synthetic homes. Existing tests cover one registry, not a cross-file commit.
2. Wire history, activity, favorites, quotes, words-first search and guarded query projections. Reads must enforce the same visibility as hot rows. Rehydrate in a verified hot transaction before editing, resuming or forking.
3. Protect retained history in session teardown, scope dismissal and empty-topic checks. Only a real hard delete retires the pointer, recording generation-specific cleanup in that transaction. Drain after durable commit, including after restart. Ship the reader bridge and confirmed-start wait before activation.
4. A separate representation change requires predecessor and rollback proof. Before activating the mover, rehearse move, complete rehydration and move again on an isolated copy. Compare counts and exact bytes. Test concurrent inserts/edits and backup across real mover commits. Never use a registry swap to undo a device cut.

## Ownership and format

Only `state_meta['archive.live:' + session_id]` authorizes a generation and its bundle digest. Hot rows win by primary key. No pointer means no cold history, even if an aborted write left a complete bundle. Never reuse a generation or replace a referenced one. Stage and durably commit cold first, reopen and verify. Under the hot writer lock recheck the entire snapshot and eligibility before deleting only verified keys, retaining search words and publishing the pointer atomically. An unread badge, open work, an unresolved foreign key, or a mismatch prevents movement.

`archive.sqlite` sits beside the **physical** registry. Version 1 stores independently compressed zlib frames, up to 100 rows each. Hash the exact uncompressed JSON bytes, not reserialized application objects; keep raw JSON fields, binary cells and referenced payload/catalog records intact. The ordered chunk manifest binds all ranges, counts, codecs, digests, session and generation. The message locator is derived, not a second authority.

Take the migration or daily lock first, then the physical pair lock, then SQLite locks. Snapshot hot before cold; cold replacement and collection cannot race a pair copy. A forward hot commit between copies is safe: the earlier hot snapshot still owns the rows. Filesystem clones retain deferred deep verification; restore verifies before promotion. The daily hot filename and migration manifest publish last. A whole-home rename takes both files; path rebasing does not copy SQLite. Device evidence slices certify only their existing domains and must never include conversation history. The device-cut veto still applies to both staged and live images. Only an otherwise admissible offline restore can exchange a pair.
