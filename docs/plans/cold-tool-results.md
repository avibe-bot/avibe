# Cold tool result storage

## Change contract

Large inline context tool results compete for space with current work. Keep appends inline. On the existing joined maintenance worker, never at startup, intern strictly smaller results before the latest clean compaction line or in Sessions silent for more than seven days. Do not change trace retention, schema, settings, notices, or vacuum policy.

- [x] Use the existing blob format, hashing and compressing the exact UTF-8 input, not a reserialization. Preserve the SQL lookup fields and leave unsafe inputs alone. Fork ancestry is hydrated by the transcript readers; restore capture uses the hydrated runtime view and saved versions own their immutable bodies. No descendant or saved-point invalidation is needed. No path currently deletes rows from `payload_blobs` because Sessions with history are archived rather than deleted; any future hard-delete path must collect unreferenced blobs alongside those events. As with Skill catalogs, direct physical SQL exposes storage; `tool_results` exposes original `content_json` through the same return mask and access floor as `tool_calls` (formatted summaries only).
- [x] Stated limit: two identical tool results share one content-addressed blob; if both stand in one chat, one damaged blob makes two unreadable rows and unreadable-history reset still refuses.
- [x] Require the compact writer epoch and at least 256 bytes saved before blob row and index overhead. Leave malformed input untouched without blocking later rows; use the full rescan delay after unexpected failures.
- [x] Pin eligibility (including Turn state, carry and return boundaries), blob insertion, event replacement and cursor progress to the same SQLite snapshot. Prepare before taking the writer; yield between bounded batches, defer on contention and roll back on Stop. Revisit skipped rows on later sweeps.
- [x] Verify the exact compressed round trip before the writer. Charge only committed event replacements to a 1 GiB raw-byte budget per UTC day in `state_meta`, atomic with cursor and blobs.
- [x] Exclude locally owned and durably open Sessions individually. Halve batch limits to 8 rows / 128 KiB during unrelated Turns; defer larger singletons to an idle sweep and on battery wait for idle. Recheck local ownership before promotion and commit. Race real WAL writes for Turn start, fork, point save/return and carry against preparation; static reader tests cannot prove a stale batch aborts without losing earlier commits.
- [x] Test the actual idle path: the reader-first fixtures alone cannot catch a stale selection, a stranded cursor, a split commit or loss of JSON spelling. Compare inline and compressed bytes and projections, including a fork, a restore capture and a separate read with the released 3.2.14 code.

## Validation

`tests/test_tool_result_compaction.py` exercises boundaries, rollback, contention, cursor resumption and query plans. `tests/test_payload_blobs.py` compares results across the production reader paths. For downgrade validation, write a fresh database with the new writer and open it read-only from a separate process importing the unmodified `v3.2.14` tag. Compare the original UTF-8 bytes, Session events, transcript and runtime tool messages, Watch ID, Activity and `tool_calls` against the inline baseline. No schema rollback or data conversion is involved.

## Emergency pause without a new release

Write `false` to `tool_result_compaction.daily_budget` in `state_meta`; each scheduled pass defers for 60 seconds before inspecting a row, and deleting the row resumes from the saved cursor:

```bash
sqlite3 -cmd '.timeout 5000' ~/.avibe/state/vibe.sqlite "INSERT INTO state_meta(key, value_json, updated_at) VALUES ('tool_result_compaction.daily_budget', 'false', strftime('%Y-%m-%dT%H:%M:%SZ','now')) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at;"
# Resume:
sqlite3 -cmd '.timeout 5000' ~/.avibe/state/vibe.sqlite "DELETE FROM state_meta WHERE key='tool_result_compaction.daily_budget';"
```
