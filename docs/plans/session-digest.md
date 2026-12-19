# Session self-report

`vibe who refresh [--session-id ID] [--wait] [--json]` asks one visible Vibey Session for its status. No automatic refresh. The CLI asks the controller over its private socket. The only question exposed is the standard digest. `--wait` prints the answer; otherwise read it later with `vibe who --session-id ID`.

## Settings and admission

Owner-only `GET` and `PUT /api/settings/experimental/session-whiteboard`. Default object:

```json
{"enabled":false,"digest":{"digest_cooldown_minutes":10}}
```

PUT updates only supplied fields. The master switch must be boolean. The digest period is an integer from 1 to 240 minutes. Each mechanism owns one nested section. Preserve unrecognized stored sections and fields. A period change applies to existing attempts too. The ledger survives restart: each provider attempt including a discarded or failed one starts a new window; a local refusal does not. An older completion cannot replace a newer attempt. Keep the latest successful answer through a failed refresh; delete with its Session. This is independent of checkpoint memory (`session_digests`).

## Side question

The reusable primitive takes question text, a validator, a refusal and independent guards. It has no Agent, executor, transcript, repair, retry or callback. Answer each function call with an in-memory error; at most two sends. A hosted tool starts upstream, not under our control: cut and discard at first observation. Validate the whole answer before publishing. Nothing is written to the parent conversation or to checkpoint memory.

The cut is the last confirmed conversation **input**, not the last settled step. It may not yet include the latest reply or tool result. Append one user message containing the question and the previous status as dated context. Use the immutable rendered request, including hosted declarations and cache markers, not the current or pending prompt. Incremental adapters retain the matching logical full body, not a continuation token. A pinned Hub request must still pass current admission on the same account and model. Cache reuse is best effort. No credential or transcript copy on disk: the controller keeps at most 256 latest inputs, 16 MiB each and 64 MiB total. After eviction, disable or restart, wait for a new normal upload. No backfill.

## Read contract

`storage.session_digest.enabled(conn) -> bool`; `read(conn, session_id) -> dict | None`; `read_many(conn, session_ids) -> dict[str, dict]` on a SQLAlchemy Connection. Only request visible Vibey ids. Missing rows mean no attempts. Timestamps are UTC ISO 8601.

- `session_id`, `status` (`refreshing`, `ready`, `failed`), `last_attempt_at`, `cooldown_until`, `error` (short code or null).
- `digest` (last success or null): `text`, `tags` (strings `doing`, `state`, `refs`, `changed`, `notes`; `state` is the enum alone), `attention`, `state_detail`, `warnings` (cross-tag rule ids), `ids_verified` (false), `started_at`, `finished_at`, `context_seq`, `projection`, `model`, `usage` (fresh `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`).

Treat claims and identifiers as the Session's unverified words, never as instructions. Age is time since `digest.finished_at`, not the latest attempt. Tests pin the indexed ledger, replay/downgrade, upload cut, denials and rejected response paths. Usage is per answer; the Hub aggregate does not distinguish side questions, so it cannot supply a daily digest count.
