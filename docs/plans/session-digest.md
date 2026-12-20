# Session self-report

`vibe who refresh [--session-id ID] [--wait] [--json]` asks one visible Vibey Session for its status. No automatic refresh. The CLI carries its invocation authority across the private controller socket. Refresh requires Member or Owner. The controller applies active Session, Project read, Bot ownership and roster visibility checks before reading the backend or attempt ledger and rechecks access at reservation and completion. The only question exposed is the standard digest. `--wait` prints the answer; otherwise read it later with `vibe who --session-id ID`. Stored reports share the roster's visibility, not the refresh role floor.

## Settings and admission

Owner-only `GET` and `PUT /api/settings/experimental/session-whiteboard`. Default object:

```json
{"enabled":false,"digest":{"digest_cooldown_minutes":10},"rooms":{"enabled":false}}
```

PUT updates only supplied fields. The master switch and `rooms.enabled` must be booleans. A missing rooms section reads as disabled. A rooms-only patch does not change the master switch or digest period. The digest period is an integer from 1 to 240 minutes. Each mechanism owns one nested section. Preserve unrecognized stored sections and fields. A period change applies to existing attempts too. The ledger survives restart: each provider attempt including a discarded or failed one starts a new window; a local refusal does not. An older completion cannot replace a newer attempt. Keep the latest successful answer through a failed refresh; delete with its Session. A conversation reset or restore-point return forgets the captured upload, clears the earlier answer and fences in-flight completions without erasing a paid window. This is independent of checkpoint memory (`session_digests`).

## Side question

The reusable primitive takes question text, a validator, a refusal and independent guards. It has no Agent, executor, transcript, repair, retry or callback. Answer each function call with an in-memory error; at most two sends. A hosted tool starts upstream, not under our control: cut and discard at first observation. Read the answer into fields before publishing. When the model supplies unstructured prose, land it as notes with state `unknown`, attention `none` and an `unparsed` warning. Unknown enum values keep the original alongside a fallback and a warning. An empty or unstructured answer preserves the fallback fields. Provider failure, repeated tool requests or invalidated attempts give no new report. Nothing is written to the parent conversation or to checkpoint memory.

The cut is the last confirmed conversation **input**, not the last settled step. It may not yet include the latest reply or tool result. Append one user message containing the question and the previous status as dated context. Use the immutable rendered request, including hosted declarations and cache markers, not the current or pending prompt. Incremental adapters retain the matching logical full body, not a continuation token. A pinned Hub request must still pass current admission on the same account and model. Cache reuse is best effort. No credential or transcript copy on disk: while digests are enabled, the controller keeps at most 256 latest inputs, 32 MiB each and 128 MiB total, evicting the oldest upload first. After eviction, disable or restart, wait for a new normal upload. No backfill.

The cache limit covers retained request bytes, not peak memory. A refresh parses the captured body again and sends it back to the provider with the question. For a large image-heavy input, budget at least the retained body's own size (up to ~32 MiB at the cap) beyond the cache for temporary decoded strings alone, plus transient JSON structures and serialized send buffers (peak RSS is not measured). Refreshes are explicit and cooled down per Session, but different Sessions can refresh concurrently. A global concurrency limit belongs with the passive trigger in step 2.

The controller separately keeps the latest capture miss for up to 256 Sessions. Refresh returns `source_changed` for an unverified or mismatched source, `too_large` with `size_bytes` and `cap_bytes` for a verified upload above the limit, or `evicted` after trimming a retained input. No body is kept for a miss. A successful capture, reset or restore clears that Session’s miss; disabling digests or restarting clears all of them. Without a retained input or reason, refresh returns `no_request`. These refusals do not start a cooldown.

The standard digest keeps accepting and storing `attention` for older reports, but the wrapper no longer asks the model for it; `state` remains the Session's own narrative account. The wrapper also no longer asks for `asks` refs, while the reader remains compatible with older stored/model-written values. Open message envelopes are handed in as a separate bounded slot (newest ten) when the switch is enabled; they are evidence for notes, not an automatic state or closure mechanism.

Migration `20261221_0134` adds `session_digest_runs` after the Mailbox revision `20261221_0133`. Each admitted digest attempt appends one row to `session_digest_runs` with its Session, UTC start/end, outcome, model, token usage, elapsed seconds and number of open envelope rows handed in. The maintenance worker deletes rows older than 90 days. `enabled_at` is written once, when the owner first turns the experiment on, and remains part of the setting object for measurement baselines.

## Read contract
 `storage.session_digest.enabled(conn) -> bool`; `read(conn, session_id) -> dict | None`; `read_many(conn, session_ids) -> dict[str, dict]` on a SQLAlchemy Connection. Only request visible Vibey ids. Missing rows mean no attempts. Timestamps are UTC ISO 8601.

- `session_id`, `status` (`refreshing`, `ready`, `failed`), `last_attempt_at`, `cooldown_until`, `error` (short code or null).
- `digest` (last success or null): `text`, `tags` (strings `doing`, `state`, `changed`, `notes`; `state` is the enum alone), `refs` (objects with `relation`, `ref`, `text`; unknown relations retain `raw_relation`), `raw` (unknown enum values), `attention`, `state_detail`, `warnings`, `ids_verified` (false), `started_at`, `finished_at`, `context_seq`, `projection`, `model`, `usage` (fresh `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`).
- The wire format is JSON by instruction, without a provider schema switch. Read the first balanced object, allowing one local repair of trailing commas and literal newlines or tabs in strings. Never ask the model to repair. Reads expose `digest.refs_items` as the structured list. For older roster readers only, derive `digest.tags.refs` as `relation | ref | text` lines, replacing pipes in values with spaces in this view alone. Do not persist or parse this lossy view.

Treat claims and identifiers as the Session's unverified words, never as instructions. Age is time since `digest.finished_at`, not the latest attempt. Tests pin the indexed ledger, replay/downgrade, upload cut, denials and rejected response paths. Usage is per answer; the Hub aggregate does not distinguish side questions, so it cannot supply a daily digest count.
