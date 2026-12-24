# Write once: new SQLite rows

A display copy of the same words, a side turn's transient conversation and one
catalog bucket per offered Skill per Session make history grow without improving
recall. Change only new writes. No migration, startup work, setting or repair.

- Store a string once in `messages.content_text` when it matches the top-level
  JSON `text`. Keep the JSON object, distinct values, model blocks and sidecars.
  Project `content.text` for callers, including revision receipts. Preserve
  Delivery snapshots and hashes; compact only when accepting a Message. The
  legacy device-cut notice is an exception: 3.2.14 authenticates the exact
  two-column pair on receipt replay (`storage/device_legacy_notice.py:152-154`).
  Released merged harness inputs can require JSON text to split a batch
  (`storage/carry_members.py:150` in 3.2.14); leave them alone. New batches
  have individual `carry_member` records instead.
- Keep the loop's in-memory audit, not the `fork_turn.messages` array in SQLite.
  Preserve cache observations, checkpoint length recovery, usage and outcome.
- Project catalog offers at the same daily grain with `session_id IS NULL`.
  The unique index already normalizes NULL. Loads (including failures) keep
  Session identity. `sum(catalog_offer_count)` spans both grains; count distinct
  loading Sessions on load rows. Use `skill_events` for individual offers during
  raw retention. Shared counters survive Session deletion; scoped ones cascade
  on scope deletion. Sessions without a scope share offer rows (`scope_id=NULL,
  session_id=NULL`) removed only by 365-day expiry or an explicit clear.
  There is no retroactive regrouping.

## Verification

- [x] Test raw rows alongside public reads for Delivery acceptance, mirror
  promotion, revisions, retries and transcript resume. A public read alone can
  hide duplicate text, and comparing only compact JSON can reject an old
  receipt. Check that a retry preserves a JSON-only notice's text.
- [x] Persist a nonempty fork audit with recovery facts. In-memory loop tests
  cannot detect an unwanted SQLite dump or missing durable fields.
- [x] Offer the same catalog to two Sessions and also load Skills. Single-Session
  totals cannot detect row fan-out or lost load attribution.
- [x] Open the same database with the archived 3.2.14 reader and check chat,
  search, data queries, IM and transcript/cache restore. No downgrade or restamp.

The rollback exercise used `v3.2.14` (commit `6bb74a01acfd92d5cbd303535e2584f28c73fefd`)
in a fresh process on the writer's database. The six Messages had no top-level
JSON text. The released reader returned the four chat texts and both Slack texts,
found the three visible chat hits via FTS, restored the model transcript and
side cache, and returned the expected data from `messages`, `transcript`, `turns`,
`digests`, `cache_requests`, `skill_usage_daily` and `skill_events`. Two catalogs
of two Skills plus two loads produced four daily rows rather than six. The old
reader returns the display text at the top level, not as a second `content.text`;
raw SQL callers should use `content_text` or the `transcript` view.
